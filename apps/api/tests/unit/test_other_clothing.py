"""Any clothing category, slice 1: `other_clothing` drafts from a template that names no
marketplace field, and no path sends it.

Two guards refuse a send and each is proved alone, with a control that takes the guard away and
sees the refusal go: (1) a template with no marketplace field is not mapped (Amazon and Flipkart),
(2) the Amazon placeholder type `NOT_CONFIRMED` is `guarded`, even with a stored definition of
that very name. Flipkart has the first guard only. No database and no socket.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest
from app.core import category_registry as cr
from app.services import generation_result as g
from app.services.listings import human_move
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.jobs import CategoryTemplate, GenerationContext
from mkos_schemas.listing import CanonicalListing
from mkos_schemas.rules import RuleSet
from tests.adapters import amazon_support as amz
from tests.adapters import flipkart_support as fk
from tests.unit.registry_meta import dictionary_keys
from tests.unit.test_amazon_mapping import _ptd, _send_paths

SLUG = "other_clothing"
MARKETS = ("amazon", "flipkart")
NOT_MAPPED = ErrorCode.CATEGORY_NOT_MAPPED


def _template(marketplace: str) -> CategoryTemplate:
    found = (amz if marketplace == "amazon" else fk).template(SLUG).template
    assert isinstance(found, CategoryTemplate)
    return found


def _rule_set(marketplace: str, category: str = SLUG) -> dict[str, Any]:
    from app.db.seed_rules import RULES_SEED_PATH

    sets = json.loads(RULES_SEED_PATH.read_text("utf-8"))
    (found,) = [s for s in sets if (s["marketplace"], s["category"]) == (marketplace, category)]
    out: dict[str, Any] = found
    return out


def _body(**attributes: Any) -> CanonicalListing:
    return amz.listing(**attributes).model_copy(update={"category": SLUG})


def _blocking(errors: Any) -> list[ErrorCode]:
    return [e.error_code for e in errors if e.severity is Severity.ERROR]


# ---- the data ----


@pytest.mark.parametrize("marketplace", MARKETS)
def test_the_template_names_dictionary_keys_only_and_asks_for_nothing(marketplace: str) -> None:
    from app.db.seed_rules import template_required

    template = _template(marketplace)
    assert template.optional_attributes and set(template.optional_attributes) == set(template.specs)
    assert set(template.specs) <= dictionary_keys()
    assert template_required(template) == set() and template.recommended_attributes == []
    for key, spec in template.specs.items():
        assert spec.marketplace_field is None and not spec.allowed_values, key
        assert spec.value_map == {}, key


@pytest.mark.parametrize("marketplace", MARKETS)
def test_the_rules_are_the_tshirt_text_rules_without_required_attributes(marketplace: str) -> None:
    def text_rules(rule_set: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in r.items() if k not in ("id", "category")}
            for r in rule_set["rules"]
            if r["rule_def"]["type"] != "required_attribute"
        ]

    mine = _rule_set(marketplace)
    assert len(mine["rules"]) == {"amazon": 12, "flipkart": 8}[marketplace]
    assert text_rules(mine) == text_rules(_rule_set(marketplace, "tshirts"))
    assert len(text_rules(mine)) == len(mine["rules"])


def test_the_row_suggests_no_hsn_and_stays_behind_the_switch() -> None:
    from app.core.config import Settings
    from app.services.category_gate import category_hidden
    from app.services.hsn_suggest import suggest_hsn

    row = cr.row(cr.registry(), SLUG)
    assert row is not None and row.hsn is None and not row.health_scored
    assert suggest_hsn(SLUG, None) is None
    pilot, other = uuid.uuid4(), uuid.uuid4()
    settings = Settings(
        _env_file=None,
        app_env="local",
        new_categories_enabled="pilot",
        v2_pilot_tenant_ids=frozenset({pilot}),
    )
    assert not category_hidden(SLUG, settings, tenant_id=pilot)
    assert category_hidden(SLUG, settings, tenant_id=other)
    assert category_hidden(SLUG, Settings(_env_file=None, app_env="local"), tenant_id=pilot)


def test_only_the_general_family_may_have_no_hsn() -> None:
    data = json.loads(cr.REGISTRY_PATH.read_text("utf-8"))
    next(r for r in data["categories"] if r["slug"] == "tshirts")["hsn"] = None
    with pytest.raises(ValueError, match="only the general family"):
        cr.parse(data)


# ---- drafting: the stub pipeline, the backend's own re-check, the marketplace check, the move ----


@pytest.mark.parametrize("marketplace", MARKETS)
def test_it_drafts_passes_the_rules_and_waits(marketplace: str) -> None:
    from app.services.rules_loader import LoadedRules
    from mkos_pipeline import run_listing_pipeline
    from tests.unit.generation_builders import context

    template = _template(marketplace)
    rules = LoadedRules(
        ruleset=RuleSet.model_validate(_rule_set(marketplace)),
        template=template,
    )
    base = context()
    ctx = GenerationContext.model_validate(
        {
            **base.model_dump(mode="json"),
            "marketplace": marketplace,
            "category": SLUG,
            "previous_version": None,
            "category_template": template.for_generation().model_dump(mode="json"),
            "marketplace_rules": rules.ruleset.model_dump(mode="json"),
        }
    )

    class Deps:
        async def validate_rules(self, listing: CanonicalListing) -> ErrorReport:
            return g.recheck(listing, rules, None, rejections={})

        async def retrieve_brand_chunks(self, *_: Any, **__: Any) -> list[Any]:
            return []

        async def validate_images(self, listing: CanonicalListing) -> list[Any]:
            return []

        async def get_model_credentials(self, purpose: str) -> Any:
            return SimpleNamespace(provider="openai", model="m")

        async def emit_node_event(self, *_: Any, **__: Any) -> None:
            return None

    result = asyncio.run(run_listing_pipeline(ctx, Deps()))
    checked = g.check_result(
        result, ctx=ctx, claim_started_at=datetime(2026, 1, 1, tzinfo=UTC), now=datetime.now(UTC)
    )
    assert isinstance(checked, g.Trusted) and checked.listing is not None
    # nothing was asked for, so the draft made nothing up
    assert checked.listing.attributes == {}
    report = g.recheck(checked.listing, rules, None, rejections={})
    assert _blocking(report.errors) == []
    move = g.map_outcome(result.terminal_state, checked.listing, report)
    assert move is g.VALIDATED  # the text is clean: only the marketplace check holds it back

    check = _marketplace_report(marketplace, checked.listing)
    assert _blocking(check.errors) == [NOT_MAPPED]
    assert g.escalate(move, check) is g.NEEDS_REVIEW


def test_the_brands_own_words_are_in_the_writers_product_facts() -> None:
    from app.core.resolved_facts import Classification, Identity, ProductFacts, for_prompt

    facts = ProductFacts(
        product_id=uuid.uuid4(),
        sku="OTH-1",
        level="style",
        identity=Identity(title="Ribbed Tank Top", product_type="tank_tops"),
        classification=Classification(category=SLUG),
    )
    body = for_prompt(facts)
    assert body["identity"]["product_type"] == "tank_tops"
    assert body["classification"]["category"] == SLUG


def _marketplace_report(marketplace: str, body: CanonicalListing) -> ErrorReport:
    if marketplace == "amazon":
        from app.adapters.amazon.mapping import preview

        return preview(amz.amazon_item(body, template=amz.template(SLUG))).report
    from app.adapters.flipkart.mapping import preview as fk_preview

    return fk_preview(fk.fk_item(body, template=fk.template(SLUG))).report


def test_a_size_and_colour_family_waits_for_the_same_one_reason() -> None:
    from app.adapters.amazon.mapping import check
    from app.adapters.flipkart.mapping import check as fk_check

    body = _body(color=None, size=None)
    amazon = amz.amazon_family(body, template=amz.template(SLUG))
    flipkart = fk.fk_family(body, template=fk.template(SLUG))
    assert _blocking(check(amazon)) == [NOT_MAPPED]
    assert _blocking(fk_check(flipkart)) == [NOT_MAPPED]


# ---- the two guards, each alone ----


def test_amazon_refuses_a_template_with_no_fields_whatever_the_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard 1 alone: the type is SHIRT (`unguarded`, never waits for a definition)."""
    from app.adapters.amazon import mapping

    bare = dataclasses.replace(amz.template(SLUG), product_type="SHIRT")
    item = amz.amazon_item(_body(), template=bare, product_type_schema=_ptd("SHIRT"))
    assert all(_send_paths(item).values())
    monkeypatch.setattr(mapping, "is_mapped", lambda template: template is not None)
    assert not any(_send_paths(item).values()), "without the guard nothing else refuses it"


def test_amazon_refuses_the_placeholder_type_even_with_fields_and_a_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard 2 alone: the template is the T-shirts one, with every Amazon field."""
    from app.adapters.amazon import constants as c

    row = cr.row(cr.registry(), SLUG)
    assert row is not None
    placeholder = row.marketplaces.amazon.product_type
    assert cr.send_state(cr.registry(), "amazon", placeholder) == "guarded"
    mapped = dataclasses.replace(amz.template("tshirts"), product_type=placeholder)
    item = amz.amazon_item(_body(), template=mapped)
    assert all(_send_paths(item).values())
    stored = dataclasses.replace(item, product_type_schema=_ptd(placeholder))
    paths = _send_paths(stored)
    assert paths["check"] and paths["create"] and paths["update"]
    monkeypatch.setattr(
        c, "SEND_STATES", MappingProxyType({**c.SEND_STATES, placeholder: "unguarded"})
    )
    assert not any(_send_paths(item).values()), "without the guard nothing else refuses it"


def test_flipkart_refuses_a_template_with_no_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters.flipkart import mapping

    item = fk.fk_item(_body(), template=fk.template(SLUG))
    assert _blocking(mapping.check(item)) == [NOT_MAPPED]
    monkeypatch.setattr(mapping, "is_mapped", lambda template: template is not None)
    assert _blocking(mapping.check(item)) == [], "without the guard nothing else refuses it"


# ---- the honest state ----


def _report(*codes: ErrorCode, severity: Severity = Severity.ERROR) -> ErrorReport:
    return ErrorReport(
        status="failed" if codes and severity is Severity.ERROR else "passed",
        errors=[
            ErrorItem(
                field="listing",
                error_code=code,
                message="m",
                severity=severity,
                source=ErrorSource.SCHEMA,
                retryable=False,
            )
            for code in codes
        ],
    )


CLEAN = ErrorReport(status="passed", errors=[])
BARCODE = ErrorCode.IDENTIFIER_MISSING


def test_a_missing_format_alone_waits_in_needs_review_never_validated() -> None:
    waiting = _report(NOT_MAPPED)
    assert g.waits_for_format(waiting)
    assert g.escalate(g.VALIDATED, waiting) is g.NEEDS_REVIEW
    assert g.escalate(g.NEEDS_REVIEW, waiting) is g.NEEDS_REVIEW
    assert g.escalate(g.BLOCKED, waiting) is g.BLOCKED
    assert human_move(CLEAN, waiting) == ("needs_review", None)


def test_a_real_problem_beside_the_missing_format_still_blocks() -> None:
    both = _report(NOT_MAPPED, BARCODE)
    assert not g.waits_for_format(both)
    assert g.escalate(g.VALIDATED, both) is g.BLOCKED
    assert human_move(CLEAN, both) == ("blocked", "validation_errors")
    assert human_move(_report(ErrorCode.BANNED_TERM), _report(NOT_MAPPED))[0] == "blocked"


def test_a_check_that_does_not_block_does_not_wait() -> None:
    assert not g.waits_for_format(None) and not g.waits_for_format(CLEAN)
    assert not g.waits_for_format(_report(NOT_MAPPED, severity=Severity.WARNING))
    assert human_move(CLEAN, None) == ("validated", None)


@pytest.mark.parametrize(
    ("adapter", "moves_to"), [(_report(NOT_MAPPED), "needs_review"), (None, None)]
)
def test_an_approved_listing_whose_format_goes_missing_loses_its_approval(
    adapter: ErrorReport | None, moves_to: str | None
) -> None:
    """Also on the photo-reject re-check (`on_reject`), which keeps an approval on warnings."""
    from app.services import listing_validate

    moves: list[dict[str, Any]] = []

    class Listings:
        async def move(self, listing: Any, **kw: Any) -> Any:
            moves.append(kw)
            return SimpleNamespace(id=listing.id, status=kw["to"])

    listing = SimpleNamespace(
        id=uuid.uuid4(), status="approved", status_reason=None, paused_at=None, archived_at=None
    )
    for on_reject in (False, True):
        moves.clear()
        asyncio.run(
            listing_validate._revalidate(
                SimpleNamespace(listings=Listings()),  # type: ignore[arg-type]
                SimpleNamespace(user_id=uuid.uuid4()),  # type: ignore[arg-type]
                listing,
                SimpleNamespace(report=CLEAN),
                adapter,
                on_reject,
            )
        )
        assert [(m["to"], m["clear_approval"]) for m in moves] == (
            [] if moves_to is None else [(moves_to, True)]
        )


# ---- a version written for another category ----


def _moved(marketplace: str, *, to: str, pinned: str) -> Any:
    """The marketplace check of a listing recategorised to `to`, its version still pinned to the
    `pinned` category's template; everything a send needs is there."""
    from app.repositories.templates import PinnedTemplate
    from app.services.adapter_check import check_source
    from tests.unit.test_adapter_check import _family, _source

    held = (amz if marketplace == "amazon" else fk).template(pinned)
    source = dataclasses.replace(
        _source(amz.listing().model_copy(update={"category": to}), marketplace=marketplace),
        category=to,
        template=PinnedTemplate(uuid.uuid4(), 1, held.product_type, None, held.template),
    )
    return check_source(source, _family(source), None)


@pytest.mark.parametrize("marketplace", MARKETS)
@pytest.mark.parametrize(("to", "pinned"), [(SLUG, "tshirts"), ("tshirts", SLUG)])
def test_a_version_written_for_another_category_blocks_until_it_is_written_again(
    marketplace: str, to: str, pinned: str
) -> None:
    """Neither send guard sees a T-shirts version moved here: its own template has every field.
    The other way, a draft moved out no longer reads as waiting for a format."""
    report = _moved(marketplace, to=to, pinned=pinned)
    assert _blocking(report.errors) == [ErrorCode.CATEGORY_MISMATCH]
    (item,) = report.errors
    assert item.field == "listing" and "Regenerate" in item.message
    assert item.source is ErrorSource.SCHEMA
    assert human_move(CLEAN, report) == ("blocked", "validation_errors")


@pytest.mark.parametrize("marketplace", MARKETS)
def test_the_known_categories_are_checked_as_before_after_a_move(marketplace: str) -> None:
    """Between two of today's categories the publish refuses it, as it did; the check does not."""
    report = _moved(marketplace, to="tshirts", pinned="ethnic_wear_kurta_sets")
    assert ErrorCode.CATEGORY_MISMATCH not in _blocking(report.errors)
