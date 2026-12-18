"""The migrator's platform loaders (`python -m app.cli dictionary sync`, `templates load`; S13 B5,
B7; `errors load`, S20 T4; `rules load`; `capabilities load`, 0046; `checks load`, V2 M1-04; DATABASE.md §5.6 :1152-1179, §5.2 :543, §8.2). The SQL
lives here, inside `app/db` (repo rule R4); the CLI only orchestrates. Every loader runs as `migrator` in one transaction: the platform
tables are SELECT-only for the app roles.

**`sync_dictionary(engine)`** upserts `mkos_schemas/data/attribute_dictionary.json` into
`attribute_definitions`, `attribute_columns` and `category_attributes`. Each upsert updates a row
only when its content (every column but `revision` and `created_at`) differs (`... DO UPDATE ...
WHERE (t.cols) IS DISTINCT FROM (EXCLUDED.cols)`), so a re-sync of an unchanged file writes no row
and never moves `revision`, and with it `rules_version` (DATABASE.md:507, :823). A key that left
the file is disabled, never deleted. The loader checks the file first: a `column` key maps at
least one typed column, an `attributes` key none, and no column maps twice.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self

from mkos_schemas.base import Slug
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import (
    ADAPTER_MARKETPLACES,
    ErrorClass,
    FixAction,
    Marketplace,
    RetryClass,
    Severity,
)
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    CONTENT_DIMENSIONS,
    MAX_CHECKS,
    MAX_DIMENSIONS,
    CheckDef,
    CheckId,
    Dimension,
    DimensionDef,
    EvaluateRequest,
    EvidenceSource,
    HealthListing,
    HealthListingRef,
    HealthSeverity,
    HealthSource,
)
from mkos_schemas.jobs import CategoryTemplate as CategoryTemplateModel
from mkos_schemas.marketplace_config import CapabilityRow, MarketplaceCapabilities
from mkos_schemas.paths import is_valid_field_path
from mkos_schemas.rules import RuleDef, RuleSet
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from sqlalchemy import Connection, func, literal_column, null, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.category_registry import Registry, registry
from app.core.category_registry import rows as registry_rows
from app.db.models.listing_health import (
    EvaluationCheck,
    EvaluationDimension,
    MarketplaceCapability,
)
from app.db.models.platform import (
    AttributeColumn,
    AttributeDefinition,
    CategoryAttribute,
    CategoryTemplate,
    MarketplaceErrorMap,
)
from app.db.models.rules import Rule

DICTIONARY_RESOURCE: Final = ("mkos_schemas", "data/attribute_dictionary.json")
Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,63}$")]
Level = Literal["brand", "style", "colour", "variant", "standalone"]
Source = Literal["seller", "document", "pim", "marketplace", "derived", "ai"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ColumnRef(_Strict):
    table: Literal["products", "brand_profiles"]
    column: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,62}$")]


class DictionaryEntry(_Strict):
    key: Key
    section: Literal[
        "identity", "classification", "attributes", "care", "compliance", "commercial", "dimensions"
    ]
    storage: Literal["column", "attributes"]
    owner_levels: Annotated[list[Level], Field(min_length=1)]
    value_type: Literal[
        "text", "text_list", "enum", "enum_list", "number", "integer", "boolean", "money",
        "measure", "composition", "object", "party",
    ]  # fmt: skip
    unit: str | None = None
    vocabulary: list[str] | None = None
    input_aliases: list[str] = Field(default_factory=list)
    is_critical: bool
    allowed_sources: Annotated[list[Source], Field(min_length=1)]
    min_confidence: Annotated[Decimal | None, Field(ge=0, le=1, decimal_places=2)] = None
    confirm_agent_captures: bool
    brd_ref: str | None = None
    enabled: bool = True
    columns: list[ColumnRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _storage_columns(self) -> DictionaryEntry:
        if (self.storage == "column") != bool(self.columns):
            raise ValueError(f"{self.key}: a column key maps >= 1 column, an attributes key none")
        if self.is_critical and ("ai" in self.allowed_sources or not self.confirm_agent_captures):
            raise ValueError(f"{self.key}: a critical key never allows ai and confirms captures")
        return self


class CategoryAttributeEntry(_Strict):
    category: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{2,64}$")]
    attribute_key: Key
    relevance: Literal["core", "common", "optional"]
    critical_override: Literal[True] | None = None
    display_order: int = 0
    enabled: bool = True


class DictionaryFile(_Strict):
    dictionary_version: Annotated[int, Field(ge=1)]
    attributes: Annotated[list[DictionaryEntry], Field(min_length=1)]
    category_attributes: list[CategoryAttributeEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> DictionaryFile:
        keys = [entry.key for entry in self.attributes]
        if len(keys) != len(set(keys)):
            raise ValueError("a dictionary key appears twice")
        columns = [(c.table, c.column) for entry in self.attributes for c in entry.columns]
        if len(columns) != len(set(columns)):
            raise ValueError("a typed column maps to two keys")
        aliases = [a for entry in self.attributes for a in entry.input_aliases]
        if len(aliases) != len(set(aliases)) or set(aliases) & set(keys):
            raise ValueError("an input alias is used twice or shadows a key")
        known = set(keys)
        for row in self.category_attributes:
            if row.attribute_key not in known:
                raise ValueError("a category attribute names an unknown key")
        return self


def load_dictionary(path: Path | None = None) -> DictionaryFile:
    if path is None:
        package, name = DICTIONARY_RESOURCE
        text = resources.files(package).joinpath(name).read_text(encoding="utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    return DictionaryFile.model_validate(json.loads(text))


@dataclass(frozen=True, slots=True)
class SyncCounts:
    inserted: int
    updated: int
    disabled: int


_DEFINITION_COLUMNS: Final = (
    "section",
    "storage",
    "owner_levels",
    "value_type",
    "unit",
    "vocabulary",
    "input_aliases",
    "is_critical",
    "allowed_sources",
    "min_confidence",
    "confirm_agent_captures",
    "brd_ref",
    "enabled",
)
_CATEGORY_COLUMNS: Final = ("relevance", "critical_override", "display_order", "enabled")


def _definition_row(entry: DictionaryEntry) -> dict[str, Any]:
    row = entry.model_dump(exclude={"columns"})
    row["owner_levels"] = list(entry.owner_levels)
    row["allowed_sources"] = list(entry.allowed_sources)
    return row


async def _upsert(
    connection: AsyncConnection,
    model: Any,
    rows: Sequence[dict[str, Any]],
    index: Sequence[str],
    compared: Sequence[str],
) -> tuple[int, int]:
    """(inserted, updated): a conflicting row is updated only when a compared column differs."""
    if not rows:
        return 0, 0
    stmt = insert(model).values(list(rows))
    table = model.__table__
    changed = tuple_(*(table.c[name] for name in compared)).is_distinct_from(
        tuple_(*(stmt.excluded[name] for name in compared))
    )
    upsert: Any = stmt.on_conflict_do_update(
        index_elements=list(index),
        set_={name: stmt.excluded[name] for name in compared},
        where=changed,
    ).returning(
        literal_column("(xmax = 0)")
    )  # xmax 0: the row was inserted, not updated
    flags = [bool(flag) for flag in (await connection.execute(upsert)).scalars()]
    inserted = sum(flags)
    return inserted, len(flags) - inserted


def _assume_migrator(connection: Connection) -> None:
    from app.db.migrations import assume_migration_role

    assume_migration_role(connection)


async def _hold_migration_lock(connection: AsyncConnection) -> None:
    """The migrations' advisory lock for this transaction, with their `lock_timeout`: an
    overlapping migrate job fails closed (55P03) instead of racing this load or waiting out the
    task timeout. Released at commit or rollback."""
    from app.db.migrations import LOCK_TIMEOUT, MIGRATION_LOCK_KEY

    await connection.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
    )


async def sync_rows(connection: AsyncConnection, dictionary: DictionaryFile) -> SyncCounts:
    """The sync on an open migrator transaction (`sync_dictionary` opens one)."""
    await connection.run_sync(_assume_migrator)
    definitions = [_definition_row(e) for e in dictionary.attributes]
    inserted, updated = await _upsert(
        connection, AttributeDefinition, definitions, ["key"], _DEFINITION_COLUMNS
    )
    keys = [e.key for e in dictionary.attributes]
    disabled = await connection.execute(
        update(AttributeDefinition)
        .where(AttributeDefinition.key.not_in(keys), AttributeDefinition.enabled.is_(True))
        .values(enabled=False)
    )
    columns = [
        {"table_name": c.table, "column_name": c.column, "attribute_key": e.key}
        for e in dictionary.attributes
        for c in e.columns
    ]
    col_inserted, col_updated = await _upsert(
        connection, AttributeColumn, columns, ["table_name", "column_name"], ["attribute_key"]
    )
    categories = [row.model_dump() for row in dictionary.category_attributes]
    cat_inserted, cat_updated = await _upsert(
        connection,
        CategoryAttribute,
        categories,
        ["category", "attribute_key"],
        _CATEGORY_COLUMNS,
    )
    return SyncCounts(
        inserted=inserted + col_inserted + cat_inserted,
        updated=updated + col_updated + cat_updated,
        disabled=int(getattr(disabled, "rowcount", 0) or 0),
    )


async def sync_dictionary(engine: AsyncEngine, path: Path | None = None) -> SyncCounts:
    """`dictionary sync`: the whole file in one migrator transaction."""
    dictionary = load_dictionary(path)
    async with engine.begin() as connection:
        return await sync_rows(connection, dictionary)


# ---- `templates load` (S13 B7; PD11; DATABASE.md §5.2 category_templates :523-545) ----
#
# `category_templates` is versioned (`ct_version_key (marketplace, category, version)`, one
# `is_current` per pair) and the 0004 guard keeps content immutable, so there is no upsert. Each
# entry, keyed on `(marketplace, category, version)`: the same key with the same content
# (canonical `attributes`, `external_category_id`, `product_type`) is a no-op; the same key with
# other content refuses the whole file ("bump version"), before any row is written; a new
# version is inserted not current (`source='manual'`, no `raw_schema_key`) and promoted when it is
# newer than the current one. The whole file is one transaction.

TEMPLATE_SOURCE: Final = "manual"


def _adapter_marketplace(marketplace: Marketplace) -> None:
    """The DB CHECKs still allow only the V1 adapters: refuse the rest before any write."""
    if marketplace not in ADAPTER_MARKETPLACES:
        raise ValueError(f"marketplace {marketplace.value} has no adapter yet")


class TemplateLoad(_Strict):
    version: Annotated[int, Field(ge=1)]
    product_type: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    template: CategoryTemplateModel

    @model_validator(mode="after")
    def _checks(self) -> TemplateLoad:
        _adapter_marketplace(self.template.marketplace)
        return self


class TemplateConflict(Exception):  # noqa: N818 - the CLI names it in its exit line
    """A stored version holds other content: the file must bump the version."""

    def __init__(self, marketplace: str, category: str, version: int) -> None:
        super().__init__(f"{marketplace}/{category} v{version}")
        self.key = f"{marketplace}/{category} v{version}"


@dataclass(frozen=True, slots=True)
class TemplateCounts:
    inserted: int
    unchanged: int
    promoted: int


def load_template_file(path: Path) -> list[TemplateLoad]:
    """The file as `list[TemplateLoad]`; `FileNotFoundError` and `ValidationError` propagate."""
    return TypeAdapter(list[TemplateLoad]).validate_json(path.read_bytes())


_TEMPLATE_KEYS: Final = frozenset({"marketplace", "category", "external_category_id"})


def _template_content(template: CategoryTemplateModel) -> dict[str, Any]:
    body: dict[str, Any] = template.model_dump(mode="json", exclude=set(_TEMPLATE_KEYS))
    return body


def _stored_template_content(attributes: Mapping[str, Any], marketplace: str, category: str) -> Any:
    """Stored `attributes` as the current model dumps them, so a version written before
    `CategoryTemplate` gained a defaulted field is the same content. Unreadable: as stored."""
    try:
        template = CategoryTemplateModel.model_validate_json(
            json.dumps({**attributes, "marketplace": marketplace, "category": category})
        )
    except ValidationError:
        return attributes
    return _template_content(template)


async def promote_template(
    connection: AsyncConnection, marketplace: str, category: str, version: int
) -> bool:
    """Make `version` the current template of `(marketplace, category)`: the two ordered
    UPDATEs of DATABASE.md:543 (the old current off, then the new one on), in the caller's
    transaction, audited with a NULL tenant. False (and nothing written) when it is already
    current. `LookupError` when that version does not exist."""
    table = CategoryTemplate.__table__
    target = (
        await connection.execute(
            select(table.c.id, table.c.is_current).where(
                table.c.marketplace == marketplace,
                table.c.category == category,
                table.c.version == version,
            )
        )
    ).one_or_none()
    if target is None:
        raise LookupError("no such template version")
    if target.is_current:
        return False
    await connection.execute(
        update(CategoryTemplate)
        .where(
            CategoryTemplate.marketplace == marketplace,
            CategoryTemplate.category == category,
            CategoryTemplate.is_current.is_(True),
        )
        .values(is_current=False)
    )
    await connection.execute(
        update(CategoryTemplate).where(CategoryTemplate.id == target.id).values(is_current=True)
    )
    await connection.execute(
        text(
            "SELECT audit(NULL, 'system', NULL, 'category_template.promoted', "
            "'category_template', :id, NULL, CAST(:after AS jsonb), :reason, NULL, NULL, NULL, "
            "NULL)"
        ),
        {
            "id": target.id,
            "after": json.dumps({"marketplace": marketplace, "category": category}),
            "reason": f"templates load: version {version}",
        },
    )
    return True


async def load_template_rows(
    connection: AsyncConnection, entries: Sequence[TemplateLoad]
) -> TemplateCounts:
    """The load on an open transaction (`load_templates` opens one, as migrator)."""
    await connection.run_sync(_assume_migrator)
    await _hold_migration_lock(connection)
    table = CategoryTemplate.__table__
    inserted = unchanged = promoted = 0
    ordered = sorted(
        entries, key=lambda e: (e.template.marketplace.value, e.template.category, e.version)
    )
    for entry in ordered:
        marketplace, category = entry.template.marketplace.value, entry.template.category
        content = _template_content(entry.template)
        stored = (
            await connection.execute(
                select(table.c.attributes, table.c.external_category_id, table.c.product_type)
                .where(
                    table.c.marketplace == marketplace,
                    table.c.category == category,
                    table.c.version == entry.version,
                )
                .with_for_update()
            )
        ).one_or_none()
        if stored is not None:
            same = (
                _stored_template_content(stored.attributes, marketplace, category) == content
                and stored.external_category_id == entry.template.external_category_id
                and stored.product_type == entry.product_type
            )
            if not same:
                raise TemplateConflict(marketplace, category, entry.version)
            unchanged += 1
            continue
        await connection.execute(
            insert(CategoryTemplate).values(
                marketplace=marketplace,
                category=category,
                version=entry.version,
                is_current=False,
                product_type=entry.product_type,
                external_category_id=entry.template.external_category_id,
                source=TEMPLATE_SOURCE,
                raw_schema_key=None,
                attributes=content,
            )
        )
        inserted += 1
        current = (
            await connection.execute(
                select(func.max(table.c.version)).where(
                    table.c.marketplace == marketplace,
                    table.c.category == category,
                    table.c.is_current.is_(True),
                )
            )
        ).scalar_one_or_none()
        if (current is None or current < entry.version) and await promote_template(
            connection, marketplace, category, entry.version
        ):
            promoted += 1
    return TemplateCounts(inserted=inserted, unchanged=unchanged, promoted=promoted)


async def load_templates(engine: AsyncEngine, entries: Sequence[TemplateLoad]) -> TemplateCounts:
    async with engine.begin() as connection:
        return await load_template_rows(connection, entries)


# ---- `errors load` (S20 T4; DATABASE.md:546-557) ----
# The file is a JSON list of `ErrorMapIn`. Rows come from observed responses or from Amazon's
# published SP-API material, never invented, and `policy_ref.observed` says which (SI9 D4):
# `app/db/seed_data/error_map.amazon.json` holds the documented Amazon rows (`observed` false;
# `policy_ref.source` names the public page: `sp-api-docs`, `amazon-seller-docs`, or
# `public-integrator-docs` with a `note` when Amazon's help needs a login; observed prod codes
# replace them as version 2 rows), and `error_map.fake.json` holds the local
# `FAKE-` codes the fake marketplace answers with. A
# row is keyed by `mem_key (marketplace, match_on, raw_value, version)`: a stored key with the
# same content is a no-op; one whose only difference is `enabled` flips `enabled` (the one
# mutable column, 0004's `error_map_guard`); any other difference refuses the whole file ("bump
# version", nothing written). Each write is audited with a NULL tenant and only `{enabled}`.

PLAIN_TEXT_MAX: Final = 500
_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_ALLOWED_PLACEHOLDERS: Final = frozenset({"{value}", "{field}", "{marketplace}"})
_ERROR_MAP_CONTENT: Final = (
    "error_code",
    "error_class",
    "retry_class",
    "severity",
    "auto_fixable",
    "fix_action",
    "field_hint",
    "plain_text",
    "seller_action",
    "policy_ref",
)


class ErrorMapShape(_Strict):
    """A seed row's shape: every `ErrorMapIn` rule but the adapter gate (MKT-05), so a row for
    a marketplace with no adapter yet can be written and checked before it can load."""

    marketplace: Marketplace
    match_on: Literal["code", "category"]
    raw_value: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    version: Annotated[int, Field(ge=1)]
    error_code: ErrorCode
    error_class: ErrorClass
    retry_class: RetryClass
    severity: Severity
    auto_fixable: bool
    fix_action: FixAction | None = None
    field_hint: str | None = None
    plain_text: Annotated[str, StringConstraints(min_length=1, max_length=PLAIN_TEXT_MAX)]
    seller_action: Annotated[str, StringConstraints(min_length=1, max_length=1000)] | None = None
    policy_ref: dict[str, Any] | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _checks(self) -> Self:
        if self.auto_fixable != (self.fix_action is not None):
            raise ValueError("auto_fixable must match fix_action (mem_fix)")
        if self.field_hint is not None and not is_valid_field_path(self.field_hint):
            raise ValueError("field_hint must be a legal field path")
        if self.raw_value != self.raw_value.strip():
            raise ValueError("raw_value has surrounding whitespace")
        for token in _PLACEHOLDER.findall(self.plain_text):
            if token not in _ALLOWED_PLACEHOLDERS:
                raise ValueError(
                    "plain_text holds a placeholder other than {value} {field} {marketplace}"
                )
        return self


class ErrorMapIn(ErrorMapShape):
    """A row `errors load` writes: the shape, then the load gate (the DB CHECKs allow only the
    adapter marketplaces)."""

    @model_validator(mode="after")
    def _load_gate(self) -> ErrorMapIn:
        _adapter_marketplace(self.marketplace)
        return self

    def content(self) -> dict[str, Any]:
        dumped = self.model_dump(mode="json")
        return {k: dumped[k] for k in _ERROR_MAP_CONTENT}


# The evidence rule of a seed file (MKT-05; DATABASE.md §5.2): a row is copied from a public page
# (`policy_ref.source` ends in `-docs`, `doc` is its https URL, `observed` false) or from an
# observed answer (`observed` true with a `note`); `public-integrator-docs` rows also carry a
# `note`. The local fake marketplace's rows (`FAKE-` / `FAKE_` codes) cite nothing. Staff-approved
# AI proposals are written by `errors proposals approve`, never by a seed file.
_SEED_SOURCE = re.compile(r"[a-z][a-z0-9-]*-docs")
_FAKE_PREFIXES: Final = ("FAKE-", "FAKE_")


def _policy_ref_problems(row: dict[str, Any]) -> list[str]:
    raw = row.get("raw_value")
    ref = row.get("policy_ref")
    if ref is None and isinstance(raw, str) and raw.startswith(_FAKE_PREFIXES):
        return []
    if not isinstance(ref, dict):
        return ["policy_ref is required (an object naming the public source)"]
    found: list[str] = []
    source = ref.get("source")
    if not isinstance(source, str) or not _SEED_SOURCE.fullmatch(source):
        found.append("policy_ref.source must name a public docs source ending in -docs")
    observed = ref.get("observed")
    if not isinstance(observed, bool):
        found.append("policy_ref.observed must be true or false")
    doc = ref.get("doc")
    if observed is not True and (not isinstance(doc, str) or not doc.startswith("https://")):
        found.append("policy_ref.doc must be the https URL of the page the row is copied from")
    note = ref.get("note")
    needs_note = source == "public-integrator-docs" or observed is True
    if needs_note and (not isinstance(note, str) or not note.strip()):
        found.append("policy_ref.note is required for an integrator page or an observed row")
    return found


def error_map_seed_problems(rows: Sequence[Any]) -> list[str]:
    """Each problem of a seed file's rows, as `row <i> (<key>): <problem>`; empty when the file
    passes. Shape (`ErrorMapShape`) and evidence only: the adapter gate is the load's, and no
    value is echoed (pydantic locations and messages only). A test-only call (MKT-05)."""
    problems: list[str] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            problems.append(f"row {index}: not an object")
            continue
        key = "/".join(str(row.get(k, "?"))[:64] for k in ("marketplace", "match_on", "raw_value"))
        label = f"row {index} ({key})"
        try:
            ErrorMapShape.model_validate(row)
        except ValidationError as exc:
            problems += [
                f"{label}: {'.'.join(str(p) for p in error['loc']) or 'row'}: {error['msg']}"
                for error in exc.errors(include_url=False, include_input=False)
            ]
        problems += [f"{label}: {problem}" for problem in _policy_ref_problems(row)]
    return problems


class ErrorMapConflict(Exception):  # noqa: N818 - the CLI names it in its exit line
    """A stored key holds other content: the file must bump the version."""

    def __init__(self, row: ErrorMapIn) -> None:
        self.key = f"{row.marketplace.value}/{row.match_on}/{row.raw_value} v{row.version}"
        super().__init__(self.key)


@dataclass(frozen=True, slots=True)
class ErrorMapCounts:
    inserted: int
    unchanged: int
    toggled: int


def load_error_map_file(path: Path) -> list[ErrorMapIn]:
    """The file as `list[ErrorMapIn]`; `FileNotFoundError` and `ValidationError` propagate."""
    return TypeAdapter(list[ErrorMapIn]).validate_json(path.read_bytes())


async def _audit_error_map(
    connection: AsyncConnection,
    row_id: Any,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
) -> None:
    await connection.execute(
        text(
            "SELECT audit(NULL, 'system', NULL, :action, 'marketplace_error_map', :id, "
            "CAST(:before AS jsonb), CAST(:after AS jsonb), 'errors load', NULL, NULL, NULL, NULL)"
        ),
        {
            "action": action,
            "id": row_id,
            "before": None if before is None else json.dumps(before),
            "after": json.dumps(after),
        },
    )


async def load_error_map_rows(
    connection: AsyncConnection, rows: Sequence[ErrorMapIn]
) -> ErrorMapCounts:
    """The load on an open transaction (`load_error_map` opens one, as migrator)."""
    await connection.run_sync(_assume_migrator)
    table = MarketplaceErrorMap.__table__
    content_cols = [table.c[name] for name in _ERROR_MAP_CONTENT]
    inserted = unchanged = toggled = 0
    seen: set[tuple[str, str, str, int]] = set()
    for row in rows:
        key = (row.marketplace.value, row.match_on, row.raw_value, row.version)
        if key in seen:
            raise ErrorMapConflict(row)
        seen.add(key)
        stored = (
            await connection.execute(
                select(table.c.id, table.c.enabled, *content_cols)
                .where(
                    table.c.marketplace == key[0],
                    table.c.match_on == key[1],
                    table.c.raw_value == key[2],
                    table.c.version == key[3],
                )
                .with_for_update()
            )
        ).one_or_none()
        content = row.content()
        if stored is None:
            row_id = (
                await connection.execute(
                    insert(MarketplaceErrorMap)
                    .values(
                        marketplace=key[0],
                        match_on=key[1],
                        raw_value=key[2],
                        version=key[3],
                        enabled=row.enabled,
                        **content,
                    )
                    .returning(table.c.id)
                )
            ).scalar_one()
            await _audit_error_map(
                connection, row_id, "marketplace_error_map.loaded", None, {"enabled": row.enabled}
            )
            inserted += 1
            continue
        held = {name: getattr(stored, name) for name in _ERROR_MAP_CONTENT}
        if held != content:
            raise ErrorMapConflict(row)
        if stored.enabled == row.enabled:
            unchanged += 1
            continue
        await connection.execute(
            update(MarketplaceErrorMap)
            .where(MarketplaceErrorMap.id == stored.id)
            .values(enabled=row.enabled)
        )
        await _audit_error_map(
            connection,
            stored.id,
            "marketplace_error_map.enabled_changed",
            {"enabled": stored.enabled},
            {"enabled": row.enabled},
        )
        toggled += 1
    return ErrorMapCounts(inserted=inserted, unchanged=unchanged, toggled=toggled)


async def load_error_map(engine: AsyncEngine, rows: Sequence[ErrorMapIn]) -> ErrorMapCounts:
    async with engine.begin() as connection:
        return await load_error_map_rows(connection, rows)


# ---- `rules load` (DATABASE.md §5.2 rules :496-508; the migrate job, after `dictionary sync`) ----
# The file is a JSON list of `RuleSet` holding platform rules only (`tenant_id` NULL; the
# committed `packages/schemas/fixtures/rules.seed.json` by default). A rule is matched on its fixed
# `id`: the same content (every stored column but `id`, `revision` and the timestamps) is a no-op;
# a difference in `enabled` alone flips it (the one mutable column, 0004's `rules_guard`, which
# takes a new revision; the resolver keeps the highest enabled version, so this is the rollback
# lever); any other difference refuses the whole file ("bump version", nothing written). The
# stored `rule_def` is read back through the current model first, so a row written before an
# additive schema field (a new key with a default) is the same content. A new id whose
# `rules_scope_key` a stored platform rule already holds is refused too, and so is an id a tenant
# rule holds. A stored platform rule missing from the file is left as stored, enabled or not: to
# retire one, keep it in the file with `"enabled": false`. Each write is audited with a NULL tenant
# and only `{enabled}`. The load holds the migration advisory lock for its transaction.

_RULE_DEF: Final[TypeAdapter[RuleDef]] = TypeAdapter(RuleDef)


def _stored_rule_def(rule_def: Any) -> Any:
    """A stored `rule_def` as the current model dumps it. Unreadable: as stored (a refusal)."""
    try:
        return _RULE_DEF.validate_json(json.dumps(rule_def)).model_dump(mode="json")
    except ValidationError:
        return rule_def


def load_rule_sets(path: Path) -> list[RuleSet]:
    """The file as `list[RuleSet]`; `FileNotFoundError` and `ValidationError` propagate."""
    adapter: TypeAdapter[list[RuleSet]] = TypeAdapter(list[RuleSet])
    return adapter.validate_json(path.read_bytes())


def _subject(rule_type: str, rule_def: Mapping[str, Any]) -> str:
    """What S7's `rules_subject_matches` CHECK expects for `rule_type`."""
    if rule_type == "image_requirement":
        return f"{rule_def.get('slot')}:{rule_def.get('check')}"
    key = {
        "claim_requires_attribute": "claim",
        "cross_field": "name",
        "pattern": "name",
        "required_attribute": "attribute",
        "allowed_values": "attribute",
        "conditional_required": "attribute",
        "fact_source": "attribute",
        "fact_backed_attribute": "attribute",
    }.get(rule_type)
    value = rule_def.get(key) if key else None
    return str(value) if value is not None else ""


def platform_rule_rows(rule_sets: Sequence[RuleSet]) -> list[dict[str, Any]]:
    """One `rules` row per rule; `ValueError` for a rule that names a tenant."""
    rows: list[dict[str, Any]] = []
    for rule_set in rule_sets:
        for rule in rule_set.rules:
            data = rule.model_dump(mode="json")
            if data.get("tenant_id") is not None:
                raise ValueError("rules.seed.json holds platform rules only")
            rule_def = data["rule_def"]
            rows.append(
                {
                    "id": uuid.UUID(data["id"]),
                    "tenant_id": None,
                    "marketplace": data["marketplace"],
                    "category": data.get("category"),
                    "field": data["field"],
                    "rule_type": rule_def["type"],
                    "subject": _subject(rule_def["type"], rule_def),
                    "pack": rule_def.get("pack", "core"),
                    "severity": data["severity"],
                    "version": data["version"],
                    "enabled": data["enabled"],
                    "rule_def": rule_def,
                }
            )
    return rows


_RULE_CONTENT: Final = (
    "tenant_id",
    "marketplace",
    "category",
    "field",
    "rule_type",
    "subject",
    "pack",
    "severity",
    "version",
    "rule_def",
)
_SCOPE: Final = ("marketplace", "category", "field", "rule_type", "subject", "pack", "version")


class RuleConflict(Exception):  # noqa: N818 - the CLI names it in its exit line
    """The file cannot load as it is: nothing is written."""

    def __init__(self, rule_id: uuid.UUID, problem: str) -> None:
        self.key = f"rule {rule_id} {problem}"
        super().__init__(self.key)


@dataclass(frozen=True, slots=True)
class RuleCounts:
    inserted: int
    unchanged: int
    toggled: int


async def _audit_rule(
    connection: AsyncConnection,
    rule_id: uuid.UUID,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
) -> None:
    await connection.execute(
        text(
            "SELECT audit(NULL, 'system', NULL, :action, 'rules', :id, CAST(:before AS jsonb), "
            "CAST(:after AS jsonb), 'rules load', NULL, NULL, NULL, NULL)"
        ),
        {
            "action": action,
            "id": rule_id,
            "before": None if before is None else json.dumps(before),
            "after": json.dumps(after),
        },
    )


def _scope_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple("" if name == "category" and row[name] is None else row[name] for name in _SCOPE)


async def load_rule_rows(connection: AsyncConnection, rule_sets: Sequence[RuleSet]) -> RuleCounts:
    """The load on an open transaction (`load_rules` opens one, as migrator)."""
    await connection.run_sync(_assume_migrator)
    await _hold_migration_lock(connection)
    table = Rule.__table__
    inserted = unchanged = toggled = 0
    seen_ids: set[uuid.UUID] = set()
    seen_scopes: set[tuple[Any, ...]] = set()
    for row in platform_rule_rows(rule_sets):
        rule_id, scope = row["id"], _scope_key(row)
        if rule_id in seen_ids:
            raise RuleConflict(rule_id, "appears twice in the file")
        if scope in seen_scopes:
            raise RuleConflict(rule_id, "repeats another rule's rules_scope_key in the file")
        seen_ids.add(rule_id)
        seen_scopes.add(scope)
        stored = (
            await connection.execute(
                select(table.c.enabled, *(table.c[name] for name in _RULE_CONTENT))
                .where(table.c.id == rule_id)
                .with_for_update()
            )
        ).one_or_none()
        if stored is None:
            twin = (
                await connection.execute(
                    select(table.c.id).where(
                        table.c.tenant_id.is_(None),
                        func.coalesce(table.c.category, "") == scope[1],
                        *(table.c[name] == row[name] for name in _SCOPE if name != "category"),
                    )
                )
            ).first()
            if twin is not None:
                raise RuleConflict(rule_id, "collides with a stored rule on rules_scope_key")
            await connection.execute(insert(Rule).values(**row))
            await _audit_rule(
                connection, rule_id, "rules.loaded", None, {"enabled": row["enabled"]}
            )
            inserted += 1
            continue
        if stored.tenant_id is not None:
            raise RuleConflict(rule_id, "is the id of a stored tenant rule")
        held = {name: stored._mapping[name] for name in _RULE_CONTENT}
        held["rule_def"] = _stored_rule_def(held["rule_def"])
        if any(held[name] != row[name] for name in _RULE_CONTENT):
            raise RuleConflict(rule_id, "already holds other content; bump version")
        if stored.enabled == row["enabled"]:
            unchanged += 1
            continue
        await connection.execute(
            update(Rule).where(Rule.id == rule_id).values(enabled=row["enabled"])
        )
        await _audit_rule(
            connection,
            rule_id,
            "rules.enabled_changed",
            {"enabled": stored.enabled},
            {"enabled": row["enabled"]},
        )
        toggled += 1
    return RuleCounts(inserted=inserted, unchanged=unchanged, toggled=toggled)


async def load_rules(engine: AsyncEngine, rule_sets: Sequence[RuleSet]) -> RuleCounts:
    async with engine.begin() as connection:
        return await load_rule_rows(connection, rule_sets)


# ---- `capabilities load` (0046, V2 v1.1 M1-05; DOC:284, 335, 337, 465-466) ----
# The file is a JSON list of the contract's `MarketplaceCapabilities` (one entry per marketplace;
# `app/db/seed_data/marketplace_capabilities.json` by default, a conservative seed: no cell is
# `live_tested` without a live-test record). `marketplace_capabilities` is versioned per
# `(marketplace, capability)` and 0046's guard keeps content immutable, so there is no upsert: a
# cell whose current row holds the same content is a no-op; a new or changed cell is inserted as
# version n+1 (not current) and promoted (the old current off, then the new one on), audited with
# a NULL tenant and only `{is_current}`. A stored cell missing from the file is left as stored. The
# whole file is one transaction, as migrator, under the migration lock, so a change loads without
# a deploy. A missing row reads as `unsupported` (fail closed).

CAPABILITIES_PATH: Final = (
    Path(__file__).resolve().parent / "seed_data" / "marketplace_capabilities.json"
)
_CAPABILITY_CONTENT: Final = ("access", "status", "fields", "restrictions", "rate_limit")


@dataclass(frozen=True, slots=True)
class CapabilityCounts:
    inserted: int
    unchanged: int


def load_capability_file(path: Path | None = None) -> list[MarketplaceCapabilities]:
    """The file as `list[MarketplaceCapabilities]`, one entry per marketplace; `ValueError` for a
    repeated marketplace. `FileNotFoundError` and `ValidationError` propagate."""
    entries = TypeAdapter(list[MarketplaceCapabilities]).validate_json(
        (path or CAPABILITIES_PATH).read_bytes()
    )
    seen = [entry.marketplace for entry in entries]
    if len(seen) != len(set(seen)):
        raise ValueError("a marketplace is listed twice")
    return entries


def _capability_content(row: CapabilityRow) -> dict[str, Any]:
    return {
        "access": row.access,
        "status": row.status,
        "fields": list(row.fields),
        "restrictions": row.restrictions,
        "rate_limit": row.rate_limit,
    }


async def load_capability_rows(
    connection: AsyncConnection, entries: Sequence[MarketplaceCapabilities]
) -> CapabilityCounts:
    """The load on an open transaction (`load_capabilities` opens one, as migrator).

    A cell is compared on its content only (`_CAPABILITY_CONTENT`); `effective_from` is the date a
    new version takes, not content, so a file that changes only `effective_from` writes nothing."""
    await connection.run_sync(_assume_migrator)
    await _hold_migration_lock(connection)
    table = MarketplaceCapability.__table__
    inserted = unchanged = 0
    for entry in sorted(entries, key=lambda e: e.marketplace.value):
        marketplace = entry.marketplace.value
        for row in sorted(entry.capabilities, key=lambda r: r.capability):
            content = _capability_content(row)
            current = (
                await connection.execute(
                    select(table.c.id, *(table.c[name] for name in _CAPABILITY_CONTENT))
                    .where(
                        table.c.marketplace == marketplace,
                        table.c.capability == row.capability,
                        table.c.is_current.is_(True),
                    )
                    .with_for_update()
                )
            ).one_or_none()
            if (
                current is not None
                and {
                    name: (list(current.fields) if name == "fields" else getattr(current, name))
                    for name in _CAPABILITY_CONTENT
                }
                == content
            ):
                unchanged += 1
                continue
            version = (
                await connection.execute(
                    select(func.coalesce(func.max(table.c.version), 0)).where(
                        table.c.marketplace == marketplace,
                        table.c.capability == row.capability,
                    )
                )
            ).scalar_one() + 1
            new_id = (
                await connection.execute(
                    insert(MarketplaceCapability)
                    .values(
                        marketplace=marketplace,
                        capability=row.capability,
                        version=version,
                        effective_from=entry.effective_from,
                        is_current=False,
                        **content,
                    )
                    .returning(table.c.id)
                )
            ).scalar_one()
            if current is not None:
                await connection.execute(
                    update(MarketplaceCapability)
                    .where(MarketplaceCapability.id == current.id)
                    .values(is_current=False)
                )
            await connection.execute(
                update(MarketplaceCapability)
                .where(MarketplaceCapability.id == new_id)
                .values(is_current=True)
            )
            await connection.execute(
                text(
                    "SELECT audit(NULL, 'system', NULL, 'marketplace_capability.promoted', "
                    "'marketplace_capabilities', :id, NULL, CAST(:after AS jsonb), :reason, NULL, "
                    "NULL, NULL, NULL)"
                ),
                {
                    "id": new_id,
                    "after": json.dumps({"is_current": True}),
                    "reason": f"capabilities load: {marketplace}/{row.capability} v{version}",
                },
            )
            inserted += 1
    return CapabilityCounts(inserted=inserted, unchanged=unchanged)


async def load_capabilities(
    engine: AsyncEngine, entries: Sequence[MarketplaceCapabilities]
) -> CapabilityCounts:
    async with engine.begin() as connection:
        return await load_capability_rows(connection, entries)


# ---- `checks load` (V2 M1-04; DOC 2.5, 2.7; 0042/01-03) ----
# The file (`app/db/seed_data/evaluation_checks.json` by default) is a `CheckFile`: sets of
# definitions, each expanded over its marketplaces x the registry's `health_scored` categories
# (W3C-25, `seed_scopes`; the seed lists no category, a one-off file may narrow to scoped ones)
# into one `(marketplace, category,
# checks_version)` version of `evaluation_dimensions` and `evaluation_checks`. Versioned like
# `category_templates`: a scan pins its `checks_version`, so a number means the same content in
# every environment. Per pair: a stored version with the same content is a no-op; a stored version
# with other content refuses the whole file ("bump checks_version"); a new version is inserted
# (not current) and, when it is the pair's highest, promoted for the WHOLE pair (every current
# dimension and check off, then every row of the new version on), so a check left out of the new
# version never stays current. A lower version never demotes the current one. The whole file is
# one transaction, as migrator, under the migration lock, and every promoted check is audited with
# a NULL tenant and only `{is_current}`. The file is validated before any connection opens: each
# pair must build a real `EvaluateRequest`, check weights add up to 100 inside each dimension,
# and the content dimensions (T S A K) add up to 100. `effective_from` is part of a version's
# content and is recorded, not scheduled: nothing (the backend, the trust check, the engine)
# compares it with a scan's `as_of`, and a new highest version is current from the load, so a
# version is loaded when it should take effect.
#
# The migrate job runs this with the default file as its last step (`docker-entrypoint.sh`,
# M5-03 #239, with the engine pin v0.9.0), so on every deploy the image's seed is loaded and a
# rerun writes nothing. With definitions present a scan gets past `CATEGORY_NOT_MAPPED`,
# reserves scan budget and reaches the engine. A new version outside a deploy is a one-off job
# (`APP_ROLE=shell`, args `-m app.cli checks load --file=...`).

CHECKS_PATH: Final = Path(__file__).resolve().parent / "seed_data" / "evaluation_checks.json"
WEIGHT_TOTAL: Final = Decimal(100)
# What a check reads (informational for the engine and the docs; a closed list so a typo fails).
RequiredInput = Literal[
    "title",
    "bullets",
    "description",
    "backend_terms",
    "attributes",
    "product_type",
    "facts",
    "category_pack",
    "keyword_clusters",
    "variants",
    "identifiers",
    "schema",
    "rules_report",
    "snapshot_status",
    "snapshot_issues",
    "restrictions_precheck",
]
# Where the fix for a failing check goes (DOC 2.6 effort: Kuinn now = 1, the seller = 2). Kept in
# line with the fix service's own table (`listing_health.fix_routes.FIX_ROUTES`, a unit test pins
# it): `fix_with_kuinn` is its AI rewrite, `ask_seller` and `reclassify` its seller question, and
# `seller_edit` / `marketplace_action` are checks Fix with Kuinn never rewrites (the seller edits
# the listing, or acts on the marketplace: a suppression, a category or brand approval).
RemediationRoute = Literal[
    "fix_with_kuinn", "ask_seller", "reclassify", "seller_edit", "marketplace_action"
]
# Which side builds the check (DOC 2.5 "Owner"): the backend's deterministic findings, or the AI
# pair's code, judge or code + judge checks. File-only: no column holds it; it must agree with the
# check type and with the contract's `BACKEND_OWNED_CHECKS`.
BuiltBy = Literal["backend", "ai_code", "ai_judge", "ai_code_judge"]
_BUILT_BY_TYPE: Final[Mapping[str, str]] = {
    "backend": "code",
    "ai_code": "code",
    "ai_judge": "judge",
    "ai_code_judge": "code_judge",
}
_SEVERITY_RANK: Final[Mapping[str, int]] = {"low": 1, "medium": 2, "high": 3, "critical": 4}
CheckWeight = Annotated[Decimal, Field(ge=0, le=100, max_digits=6, decimal_places=3)]
DimensionWeight = Annotated[Decimal, Field(gt=0, le=100, max_digits=6, decimal_places=3)]
NoteText = Annotated[str, StringConstraints(min_length=1, max_length=200, strip_whitespace=True)]


class SeverityRule(_Strict):
    """The issue severity a failing or warning check gets (DOC 2.6: "set by a rule per check,
    never by model opinion"). `critical` is for hard gates only."""

    fail: HealthSeverity
    warn: HealthSeverity

    @model_validator(mode="after")
    def _warn_not_worse(self) -> SeverityRule:
        if _SEVERITY_RANK[self.warn] > _SEVERITY_RANK[self.fail]:
            raise ValueError("a warning is never more severe than a failure")
        if self.warn == "critical":
            raise ValueError("a warning is never critical")
        return self


class Applicability(_Strict):
    """When a check applies (stored in `evaluation_checks.applicability`): `applicable` false
    makes the engine answer `not_applicable` with `note`; `sources` limits it to those listing
    sources (C01, C02, C04 are not measured on a draft). No marketplace names: the row is already
    one marketplace's."""

    applicable: bool = True
    sources: Annotated[list[HealthSource], Field(min_length=1, max_length=3)] | None = None
    note: NoteText | None = None

    @model_validator(mode="after")
    def _rules(self) -> Applicability:
        if not self.applicable and self.note is None:
            raise ValueError("a check that does not apply says why (note)")
        if self.sources is not None and len(set(self.sources)) != len(self.sources):
            raise ValueError("sources must be unique")
        return self


class CheckSeed(_Strict):
    check_id: CheckId
    name: Annotated[str, StringConstraints(min_length=1, max_length=200, strip_whitespace=True)]
    weight: CheckWeight
    check_type: EvidenceSource
    built_by: BuiltBy
    required_inputs: Annotated[list[RequiredInput], Field(max_length=20)] = Field(
        default_factory=list
    )
    severity_rule: SeverityRule
    hard_gate: bool
    owner_check: CheckId | None = None
    evidence_required: bool = True
    remediation_route: RemediationRoute
    applicability: Applicability | None = None
    applicability_by_marketplace: dict[Marketplace, Applicability] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _rules(self) -> CheckSeed:
        cid = self.check_id
        if _BUILT_BY_TYPE[self.built_by] != self.check_type:
            raise ValueError(f"{cid}: built_by {self.built_by} is not a {self.check_type} check")
        if (self.built_by == "backend") != (cid in BACKEND_OWNED_CHECKS):
            raise ValueError(
                f"{cid}: only the contract's backend-owned checks are built_by backend"
            )
        if self.hard_gate != (self.severity_rule.fail == "critical"):
            raise ValueError(f"{cid}: a failure is critical exactly when the check is a hard gate")
        if len(set(self.required_inputs)) != len(self.required_inputs):
            raise ValueError(f"{cid}: required_inputs must be unique")
        if self.owner_check == cid:
            raise ValueError(f"{cid}: a check is not its own owner check")
        return self


class DimensionSeed(_Strict):
    dimension: Dimension
    name: Annotated[str, StringConstraints(min_length=1, max_length=120, strip_whitespace=True)]
    weight: DimensionWeight


class CheckSet(_Strict):
    """One `checks_version` of the same definitions for every marketplace listed x every
    scoped category (W3C-25: `seed_scopes`, the registry's `health_scored` rows). The seed names
    no category. A one-off file may narrow a set to `categories` (a version bump for one
    category), each of which must be a scoped registry category: the registry alone decides
    what is scoped."""

    checks_version: Annotated[int, Field(ge=1)]
    effective_from: AwareDatetime
    marketplaces: Annotated[list[Marketplace], Field(min_length=1, max_length=5)]
    categories: Annotated[list[Slug], Field(min_length=1, max_length=64)] | None = None
    dimensions: Annotated[list[DimensionSeed], Field(min_length=1, max_length=MAX_DIMENSIONS)]
    checks: Annotated[list[CheckSeed], Field(min_length=1, max_length=MAX_CHECKS)]

    @model_validator(mode="after")
    def _rules(self) -> CheckSet:
        for what, values in (
            ("marketplaces", [m.value for m in self.marketplaces]),
            ("categories", list(self.categories or ())),
            ("dimensions", [d.dimension for d in self.dimensions]),
            ("checks", [c.check_id for c in self.checks]),
        ):
            if len(set(values)) != len(values):
                raise ValueError(f"{what} must be unique")
        dims = {d.dimension: d.weight for d in self.dimensions}
        sums: dict[str, Decimal] = dict.fromkeys(dims, Decimal(0))
        ids = {c.check_id for c in self.checks}
        for check in self.checks:
            letter = check.check_id[0]
            if letter not in dims:
                raise ValueError(f"{check.check_id}: dimension {letter} is not in dimensions")
            sums[letter] += check.weight
            if check.owner_check is not None and check.owner_check not in ids:
                raise ValueError(f"{check.check_id}: owner check {check.owner_check} is not here")
            stray = set(check.applicability_by_marketplace) - set(self.marketplaces)
            if stray:
                raise ValueError(f"{check.check_id}: applicability names an unlisted marketplace")
        for dimension, total in sums.items():
            if total != WEIGHT_TOTAL:
                raise ValueError(f"dimension {dimension}: check weights add up to {total}, not 100")
        content = [w for d, w in dims.items() if d in CONTENT_DIMENSIONS]
        if content and sum(content, Decimal(0)) != WEIGHT_TOTAL:
            raise ValueError("the content dimensions (T S A K) must add up to 100")
        return self


class CheckFile(_Strict):
    sets: Annotated[list[CheckSet], Field(min_length=1, max_length=50)]


@dataclass(frozen=True, slots=True)
class PairDefs:
    """One `(marketplace, category, checks_version)` as rows: the contract's own row types."""

    marketplace: str
    category: str
    checks_version: int
    dimensions: tuple[DimensionDef, ...]
    checks: tuple[CheckDef, ...]

    @property
    def key(self) -> tuple[str, str]:
        return (self.marketplace, self.category)


# A version's content: dimension -> (name, weight, effective_from) and check id -> its columns
PairContent = tuple[dict[str, tuple[Any, ...]], dict[str, tuple[Any, ...]]]


def _check_def(check: CheckSeed, marketplace: Marketplace, effective_from: Any) -> CheckDef:
    applies = check.applicability_by_marketplace.get(marketplace, check.applicability)
    return CheckDef(
        check_id=check.check_id,
        dimension=check.check_id[0],
        name=check.name,
        weight=check.weight,
        check_type=check.check_type,
        required_inputs=list(check.required_inputs),
        severity_rule=check.severity_rule.model_dump(mode="json"),
        hard_gate=check.hard_gate,
        owner_check=check.owner_check,
        evidence_required=check.evidence_required,
        remediation_route=check.remediation_route,
        applicability=(
            None if applies is None else applies.model_dump(mode="json", exclude_none=True)
        ),
        effective_from=effective_from,
    )


def _as_request(pair: PairDefs) -> EvaluateRequest:
    """The pair as a real engine request (an empty draft): the contract's own cross-row rules
    (owner checks, judge gates, secret-named keys in the free dicts) refuse a bad pair here."""
    marketplace = Marketplace(pair.marketplace)
    return EvaluateRequest(
        request_id="checks-load",
        tenant_id=uuid.UUID(int=0),
        as_of=pair.dimensions[0].effective_from,
        listing=HealthListing(source="kuinn_draft", marketplace=marketplace),
        ref=HealthListingRef(
            source="kuinn_draft",
            listing_version_id=uuid.UUID(int=0),
            marketplace=marketplace,
            category=pair.category,
        ),
        checks_version=pair.checks_version,
        dimensions=list(pair.dimensions),
        checks=list(pair.checks),
    )


def seed_scopes(reg: Registry) -> tuple[str, ...]:
    """W3C-25 (v2-7 T27, B4): the categories a check set covers, the registry's rows with
    `health_scored`, switch-gated rows included, in file order. Lamps (`health_scored: false`)
    is out, so today's 7 give the same 14 pairs as the hand-listed seed and the first
    registry-scoped load is a no-op; a new `health_scored` row adds its pairs (inserted, never a
    conflict), and a row with `health_scored: false` adds none."""
    return tuple(r.slug for r in registry_rows(reg) if r.health_scored)


def _set_scopes(check_set: CheckSet, scopes: tuple[str, ...]) -> tuple[str, ...]:
    """The set's categories: every scope, or the ones it narrows to (each must be a scope)."""
    if check_set.categories is None:
        return scopes
    for category in check_set.categories:
        if category not in scopes:
            raise ValueError(f"{category} is not a health-scored registry category")
    return tuple(check_set.categories)


def expand_check_file(data: CheckFile, reg: Registry | None = None) -> list[PairDefs]:
    """Every pair version of the file over `seed_scopes(reg)` (default: the shipped registry),
    sorted; `ValueError` for a pair version listed twice and `ValidationError` for one the
    contract refuses."""
    pairs: list[PairDefs] = []
    seen: set[tuple[str, str, int]] = set()
    scopes = seed_scopes(registry() if reg is None else reg)
    for check_set in data.sets:
        for marketplace in check_set.marketplaces:
            for category in _set_scopes(check_set, scopes):
                key = (marketplace.value, category, check_set.checks_version)
                if key in seen:
                    raise ValueError(f"{key[0]}/{key[1]} v{key[2]} is listed twice")
                seen.add(key)
                pair = PairDefs(
                    marketplace=marketplace.value,
                    category=category,
                    checks_version=check_set.checks_version,
                    dimensions=tuple(
                        DimensionDef(
                            dimension=d.dimension,
                            name=d.name,
                            weight=d.weight,
                            effective_from=check_set.effective_from,
                        )
                        for d in check_set.dimensions
                    ),
                    checks=tuple(
                        _check_def(c, marketplace, check_set.effective_from)
                        for c in check_set.checks
                    ),
                )
                _as_request(pair)
                pairs.append(pair)
    return sorted(pairs, key=lambda p: (p.marketplace, p.category, p.checks_version))


def load_check_file(path: Path | None = None, reg: Registry | None = None) -> list[PairDefs]:
    """The file, validated and expanded over the registry's scopes; `FileNotFoundError`,
    `ValidationError` and `ValueError` propagate."""
    return expand_check_file(CheckFile.model_validate_json((path or CHECKS_PATH).read_bytes()), reg)


def _dimension_content(
    dimension: str, name: str, weight: Any, effective_from: Any
) -> tuple[Any, ...]:
    return (dimension, name, Decimal(weight), effective_from)


def _check_content(**row: Any) -> tuple[Any, ...]:
    return (
        row["dimension"],
        row["name"],
        Decimal(row["weight"]),
        row["check_type"],
        tuple(row["required_inputs"] or ()),
        row["severity_rule"],
        row["hard_gate"],
        row["owner_check"],
        row["evidence_required"],
        row["remediation_route"],
        row["applicability"],
        row["effective_from"],
    )


def pair_content(pair: PairDefs) -> PairContent:
    return (
        {
            d.dimension: _dimension_content(d.dimension, d.name, d.weight, d.effective_from)
            for d in pair.dimensions
        },
        {
            c.check_id: _check_content(
                dimension=c.dimension,
                name=c.name,
                weight=c.weight,
                check_type=c.check_type,
                required_inputs=c.required_inputs,
                severity_rule=c.severity_rule,
                hard_gate=c.hard_gate,
                owner_check=c.owner_check,
                evidence_required=c.evidence_required,
                remediation_route=c.remediation_route,
                applicability=c.applicability,
                effective_from=c.effective_from,
            )
            for c in pair.checks
        },
    )


@dataclass(frozen=True, slots=True)
class StoredPair:
    """What one `(marketplace, category)` holds: each stored version's content, and the
    versions whose rows are current."""

    versions: Mapping[int, PairContent]
    current: frozenset[int]


class ChecksConflict(Exception):  # noqa: N818 - the CLI names it in its exit line
    """A stored version holds other content: the file must bump `checks_version`."""

    def __init__(self, marketplace: str, category: str, version: int) -> None:
        super().__init__(f"{marketplace}/{category} v{version}")
        self.key = f"{marketplace}/{category} v{version}"


@dataclass(frozen=True, slots=True)
class ChecksPlan:
    inserts: tuple[PairDefs, ...]
    unchanged: tuple[PairDefs, ...]
    promotions: tuple[tuple[str, str, int], ...]  # (marketplace, category, version)


def plan_checks_load(
    pairs: Sequence[PairDefs], stored: Mapping[tuple[str, str], StoredPair]
) -> ChecksPlan:
    """The load as a pure decision: which pair versions to insert, which are already there, and
    which version each pair promotes (its highest, when that is above every current one).
    `ChecksConflict` when a stored version holds other content."""
    inserts: list[PairDefs] = []
    unchanged: list[PairDefs] = []
    highest: dict[tuple[str, str], int] = {}
    for pair in pairs:
        have = stored.get(pair.key)
        held = None if have is None else have.versions.get(pair.checks_version)
        if held is None:
            inserts.append(pair)
        elif held != pair_content(pair):
            raise ChecksConflict(pair.marketplace, pair.category, pair.checks_version)
        else:
            unchanged.append(pair)
        highest[pair.key] = max(highest.get(pair.key, 0), pair.checks_version)
    promotions: list[tuple[str, str, int]] = []
    for key, version in sorted(highest.items()):
        have = stored.get(key)
        current = frozenset() if have is None else have.current
        if current == {version}:
            continue
        if current and max(current) > version:
            continue  # a lower version never demotes the current one
        promotions.append((key[0], key[1], version))
    return ChecksPlan(tuple(inserts), tuple(unchanged), tuple(promotions))


@dataclass(frozen=True, slots=True)
class ChecksCounts:
    inserted: int
    unchanged: int
    promoted: int


_CHECK_COLUMNS: Final = (
    "dimension",
    "name",
    "weight",
    "check_type",
    "required_inputs",
    "severity_rule",
    "hard_gate",
    "evidence_required",
    "remediation_route",
    "applicability",
    "effective_from",
)


async def _stored_pairs(
    connection: AsyncConnection, keys: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], StoredPair]:
    if not keys:
        return {}
    dims_t, checks_t = EvaluationDimension.__table__, EvaluationCheck.__table__
    contents: dict[tuple[str, str], dict[int, PairContent]] = {}
    current: dict[tuple[str, str], set[int]] = {}
    dim_rows = await connection.execute(
        select(dims_t).where(tuple_(dims_t.c.marketplace, dims_t.c.category).in_(keys))
    )
    for row in dim_rows.mappings():
        key = (row["marketplace"], row["category"])
        version = contents.setdefault(key, {}).setdefault(row["checks_version"], ({}, {}))
        version[0][row["dimension"]] = _dimension_content(
            row["dimension"], row["name"], row["weight"], row["effective_from"]
        )
        if row["is_current"]:
            current.setdefault(key, set()).add(row["checks_version"])
    check_rows = await connection.execute(
        select(checks_t).where(tuple_(checks_t.c.marketplace, checks_t.c.category).in_(keys))
    )
    for row in check_rows.mappings():
        key = (row["marketplace"], row["category"])
        version = contents.setdefault(key, {}).setdefault(row["checks_version"], ({}, {}))
        version[1][row["check_id"]] = _check_content(
            **{name: row[name] for name in _CHECK_COLUMNS}, owner_check=row["owner_check_id"]
        )
        if row["is_current"]:
            current.setdefault(key, set()).add(row["checks_version"])
    return {
        key: StoredPair(versions=versions, current=frozenset(current.get(key, ())))
        for key, versions in contents.items()
    }


def _sql_null(value: dict[str, Any] | None) -> Any:
    """A missing JSON object as SQL NULL: the JSONB columns bind Python None as JSON `null`
    (`none_as_null` is off), which their `jsonb_typeof(...) = 'object'` CHECK refuses."""
    return null() if value is None else value


async def _insert_pair(connection: AsyncConnection, pair: PairDefs) -> None:
    """The pair version's rows, not current: dimensions first (the checks' FK target)."""
    base = {
        "marketplace": pair.marketplace,
        "category": pair.category,
        "checks_version": pair.checks_version,
        "is_current": False,
    }
    await connection.execute(
        insert(EvaluationDimension),
        [
            {
                **base,
                "dimension": d.dimension,
                "name": d.name,
                "weight": d.weight,
                "effective_from": d.effective_from,
            }
            for d in pair.dimensions
        ],
    )
    await connection.execute(
        insert(EvaluationCheck),
        [
            {
                **base,
                "check_id": c.check_id,
                "dimension": c.dimension,
                "name": c.name,
                "weight": c.weight,
                "check_type": c.check_type,
                "required_inputs": list(c.required_inputs),
                "severity_rule": _sql_null(c.severity_rule),
                "hard_gate": c.hard_gate,
                "owner_check_id": c.owner_check,
                "evidence_required": c.evidence_required,
                "remediation_route": c.remediation_route,
                "applicability": _sql_null(c.applicability),
                "effective_from": c.effective_from,
            }
            for c in pair.checks
        ],
    )


async def _promote_pair(
    connection: AsyncConnection, marketplace: str, category: str, version: int
) -> None:
    """The whole pair moves to `version`: every current row off, then the version's rows on
    (the partial unique indexes allow one current row per key), audited per check."""
    for model in (EvaluationCheck, EvaluationDimension):
        await connection.execute(
            update(model)
            .where(
                model.marketplace == marketplace,
                model.category == category,
                model.is_current.is_(True),
            )
            .values(is_current=False)
        )
    await connection.execute(
        update(EvaluationDimension)
        .where(
            EvaluationDimension.marketplace == marketplace,
            EvaluationDimension.category == category,
            EvaluationDimension.checks_version == version,
        )
        .values(is_current=True)
    )
    promoted = (
        (
            await connection.execute(
                update(EvaluationCheck)
                .where(
                    EvaluationCheck.marketplace == marketplace,
                    EvaluationCheck.category == category,
                    EvaluationCheck.checks_version == version,
                )
                .values(is_current=True)
                .returning(EvaluationCheck.id)
            )
        )
        .scalars()
        .all()
    )
    await connection.execute(
        text(
            "SELECT audit(NULL, 'system', NULL, 'evaluation_check.promoted', 'evaluation_checks', "
            "id, NULL, CAST(:after AS jsonb), :reason, NULL, NULL, NULL, NULL) "
            "FROM unnest(CAST(:ids AS uuid[])) AS id"
        ),
        {
            "ids": list(promoted),
            "after": json.dumps({"is_current": True}),
            "reason": f"checks load: {marketplace}/{category} v{version}",
        },
    )


async def load_check_rows(connection: AsyncConnection, pairs: Sequence[PairDefs]) -> ChecksCounts:
    """The load on an open transaction (`load_checks` opens one, as migrator)."""
    await connection.run_sync(_assume_migrator)
    await _hold_migration_lock(connection)
    stored = await _stored_pairs(connection, sorted({p.key for p in pairs}))
    plan = plan_checks_load(pairs, stored)
    for pair in plan.inserts:
        await _insert_pair(connection, pair)
    for marketplace, category, version in plan.promotions:
        await _promote_pair(connection, marketplace, category, version)
    return ChecksCounts(
        inserted=len(plan.inserts), unchanged=len(plan.unchanged), promoted=len(plan.promotions)
    )


async def load_checks(engine: AsyncEngine, pairs: Sequence[PairDefs]) -> ChecksCounts:
    async with engine.begin() as connection:
        return await load_check_rows(connection, pairs)
