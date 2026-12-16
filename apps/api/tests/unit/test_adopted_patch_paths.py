"""v2-5 W2-A T25 (AC11; PLAN D6): `adopted_patch_paths`, the only paths an adopted listing is
sent, and `blocks_adopted`, the D8 rule its approve gates use. Pure, no database."""

from __future__ import annotations

import re
import unicodedata
import uuid

from app.adapters.base import submitted_fields
from app.services.publish_rules import adopted_patch_paths, blocks_adopted
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.enums import ImageSlot
from mkos_schemas.listing import CanonicalListing, ImageRef
from tests.adapters.contract import sample_listing

BASE = sample_listing()


def _with(**content: object) -> CanonicalListing:
    return BASE.model_copy(update={"content": BASE.content.model_copy(update=content)})


def _attrs(**values: object) -> CanonicalListing:
    merged = {**BASE.attributes, **values}
    return BASE.model_copy(
        update={"attributes": {k: v for k, v in merged.items() if v is not None}}
    )


def test_equal_versions_change_nothing() -> None:
    assert adopted_patch_paths(BASE, BASE.model_copy()) == ()


def test_one_changed_bullet_is_the_whole_bullets_path() -> None:
    bullets = list(BASE.content.bullets)
    bullets[0] = bullets[0] + " (softer)"
    assert adopted_patch_paths(BASE, _with(bullets=bullets)) == ("content.bullets",)


def test_reordered_bullets_are_the_whole_bullets_path() -> None:
    bullets = list(reversed(BASE.content.bullets))
    assert len(bullets) > 1
    assert adopted_patch_paths(BASE, _with(bullets=bullets)) == ("content.bullets",)


def test_title_and_description() -> None:
    got = adopted_patch_paths(BASE, _with(title="A new title", description="A new description"))
    assert got == ("content.description", "content.title")


def test_a_changed_attribute_is_its_path() -> None:
    key = sorted(BASE.attributes)[0]
    assert adopted_patch_paths(BASE, _attrs(**{key: "changed value"})) == (f"attributes.{key}",)


def test_a_new_keyword_list_is_its_path() -> None:
    approved = BASE.model_copy(
        update={"keywords": BASE.keywords.model_copy(update={"hidden_terms": ["breathable"]})}
    )
    assert "keywords.hidden_terms" in adopted_patch_paths(BASE, approved)


def test_a_removed_attribute_alone_sends_nothing() -> None:
    """Provisional (T25 conflict): the PATCH carries `replace` ops only, so a removal is not
    sent and is no diff."""
    key = sorted(BASE.attributes)[0]
    assert adopted_patch_paths(BASE, _attrs(**{key: None})) == ()


def test_an_image_change_alone_sends_nothing() -> None:
    image = ImageRef(image_id=uuid.uuid4(), slot=ImageSlot.MAIN)
    assert adopted_patch_paths(BASE, BASE.model_copy(update={"images": [image]})) == ()


def test_unicode_nfc_equal_text_is_not_a_change() -> None:
    composed = _with(title="Café kurta")
    decomposed = _with(title="Café kurta")
    assert unicodedata.normalize("NFC", decomposed.content.title) == composed.content.title
    assert adopted_patch_paths(composed, decomposed) == ()


def test_no_published_version_counts_every_text_path_as_changed() -> None:
    got = adopted_patch_paths(None, BASE)
    assert {"content.title", "content.bullets", "content.description"} <= set(got)
    assert not any(p.startswith("images") for p in got)


_TEXT = st.text(
    alphabet=st.characters(categories=("L", "N", "Zs")), min_size=1, max_size=30
).filter(lambda s: s.strip() != "")


@settings(max_examples=150, deadline=None)
@given(
    title=_TEXT,
    bullets=st.lists(_TEXT, min_size=1, max_size=4),
    attrs=st.dictionaries(st.sampled_from(["color", "fit_type", "neck", "material"]), _TEXT),
    images=st.integers(min_value=0, max_value=3),
)
def test_property_the_diff_is_inside_the_submitted_text(
    title: str, bullets: list[str], attrs: dict[str, str], images: int
) -> None:
    approved = BASE.model_copy(
        update={
            "content": BASE.content.model_copy(update={"title": title, "bullets": bullets}),
            "attributes": {**BASE.attributes, **attrs},
            "images": [
                ImageRef(image_id=uuid.uuid4(), slot=ImageSlot.SECONDARY, position=i)
                for i in range(images)
            ],
        }
    )
    got = adopted_patch_paths(BASE, approved)
    allowed = set(submitted_fields(approved))
    assert set(got) <= allowed
    assert list(got) == sorted(got)
    for path in got:
        assert not path.startswith(("images", "facts.")), path
        assert not re.search(r"\[[0-9]+\]", path), path
    projection_equal = (
        approved.content == BASE.content
        and approved.keywords == BASE.keywords
        and approved.attributes == BASE.attributes
    )
    assert (got == ()) == projection_equal


# ---- blocks_adopted (D8) ----

CHANGED = frozenset({"content.title", "content.bullets"})


def test_images_never_block_an_adopted_listing() -> None:
    assert not blocks_adopted("images", CHANGED)
    assert not blocks_adopted("images[3]", CHANGED)


def test_text_blocks_only_inside_the_diff() -> None:
    assert blocks_adopted("content.title", CHANGED)
    assert blocks_adopted("content.bullets[2]", CHANGED)
    assert not blocks_adopted("content.description", CHANGED)
    assert not blocks_adopted("attributes.material", CHANGED)
    assert blocks_adopted("attributes.material", CHANGED | {"attributes.material"})


def test_a_seller_fact_never_blocks_an_adopted_listing() -> None:
    """T24 default: facts are neither managed nor sent for an adopted listing."""
    assert not blocks_adopted("facts.mrp", CHANGED)
    assert not blocks_adopted("facts.manufacturer", frozenset())


def test_a_whole_listing_item_keeps_blocking() -> None:
    """Provisional deviation from the T24 default: the PATCH would be refused too."""
    assert blocks_adopted("listing", CHANGED)
    assert blocks_adopted("variants", frozenset())


# ---- removals (review finding 2): never sent, so refused ----


def test_removed_attribute_is_a_removal_not_a_patch_path() -> None:
    from app.services.publish_rules import adopted_removed_paths

    key = sorted(BASE.attributes)[0]
    approved = _attrs(**{key: None})
    assert adopted_removed_paths(BASE, approved) == (f"attributes.{key}",)
    assert f"attributes.{key}" not in adopted_patch_paths(BASE, approved)


def test_emptied_keywords_and_blanked_attribute_are_removals() -> None:
    from app.services.publish_rules import adopted_removed_paths

    published = BASE.model_copy(
        update={"keywords": BASE.keywords.model_copy(update={"search_terms": ["linen kurta"]})}
    )
    key = sorted(BASE.attributes)[0]
    approved = _attrs(**{key: "  "}).model_copy(
        update={"keywords": BASE.keywords.model_copy(update={"search_terms": []})}
    )
    assert adopted_removed_paths(published, approved) == (
        f"attributes.{key}",
        "keywords.search_terms",
    )


def test_changes_and_additions_are_not_removals() -> None:
    from app.services.publish_rules import adopted_removed_paths

    key = sorted(BASE.attributes)[0]
    approved = _attrs(**{key: "changed", "new_key": "added"})
    assert adopted_removed_paths(BASE, _with(title="New")) == ()
    assert adopted_removed_paths(BASE, approved) == ()
    assert adopted_removed_paths(None, BASE) == ()


# ---- review gap A (T4): a generation of an adopted listing keeps the published text it left out


def test_a_generation_keeps_published_search_terms_and_attribute_it_left_out() -> None:
    from app.services.publish_rules import adopted_removed_paths, keep_published_text

    key = sorted(BASE.attributes)[0]
    published = BASE.model_copy(
        update={"keywords": BASE.keywords.model_copy(update={"search_terms": ["kurta", "cotton"]})}
    )
    generated = _attrs(**{key: None}).model_copy(
        update={
            "content": BASE.content.model_copy(update={"title": "A regenerated title"}),
            "keywords": BASE.keywords.model_copy(update={"search_terms": []}),
        }
    )
    assert adopted_removed_paths(published, generated) == (
        f"attributes.{key}",
        "keywords.search_terms",
    )
    kept = keep_published_text(published, generated)
    assert adopted_removed_paths(published, kept) == ()
    assert kept.keywords.search_terms == ["kurta", "cotton"]
    assert kept.attributes[key] == BASE.attributes[key]
    # what the generation changed is kept as generated, and is the only path the PATCH sends
    assert kept.content.title == "A regenerated title"
    assert adopted_patch_paths(published, kept) == ("content.title",)


def test_a_generation_that_removes_nothing_is_returned_as_is() -> None:
    from app.services.publish_rules import keep_published_text

    generated = _with(title="A regenerated title")
    assert keep_published_text(BASE, generated) is generated
    assert keep_published_text(None, generated) is generated


async def test_a_kuinn_generation_is_never_given_published_text() -> None:
    """Guard: `adopted_generated` leaves a Kuinn (not import-rooted) listing's content as the
    generation wrote it, with no adopted scope, and reads no version."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.adopted_checks import adopted_generated

    generated = BASE.model_copy(
        update={"keywords": BASE.keywords.model_copy(update={"search_terms": []})}
    )
    uow = SimpleNamespace(
        listings=SimpleNamespace(import_rooted=AsyncMock(return_value=False)),
        listing_versions=SimpleNamespace(get=AsyncMock()),
    )
    listing = SimpleNamespace(id=uuid.uuid4(), published_version_id=uuid.uuid4())
    content, scope = await adopted_generated(uow, listing, generated)  # type: ignore[arg-type]
    assert content is generated and scope is None
    uow.listing_versions.get.assert_not_awaited()
