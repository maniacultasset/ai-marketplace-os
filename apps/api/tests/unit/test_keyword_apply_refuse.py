"""v2-6 (Week 2; V2-W2-0047-DESIGN 9 Q6 default): the keyword apply refuses, before any version is
written, when the Rules Engine or the local marketplace check reports a blocking item on the
search terms it edits; a block elsewhere (one the edit did not cause) and a warning never refuse.
A plain seller edit passes no path and is unchanged. The DB proof is
`tests/integration/test_keyword_apply.py`."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import InputError
from app.services import listing_edit
from app.services.market_data import keywords
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.listing import ListingKeywords

PATHS = (keywords.SEARCH_TERMS,)


def report(field: str, severity: Severity = Severity.ERROR) -> ErrorReport:
    item = ErrorItem(
        field=field,
        error_code=ErrorCode.VALIDATION_FAILED,
        severity=severity,
        message="A rule failed.",
        source=ErrorSource.RULES_ENGINE,
        retryable=False,
    )
    return ErrorReport(status="failed", errors=[item])


@pytest.mark.parametrize("field", ["keywords.search_terms", "keywords.search_terms[3]"])
def test_a_blocking_item_on_the_search_terms_refuses(field: str) -> None:
    with pytest.raises(InputError) as refused:
        listing_edit.refuse_blocking((None, report(field)), PATHS)
    assert refused.value.code is ErrorCode.VALIDATION_FAILED
    assert refused.value.field == field


@pytest.mark.parametrize(
    "reports",
    [
        (report("content.title"), None),
        (report("keywords.search_terms[0]", Severity.WARNING), None),
        (ErrorReport(status="passed"), ErrorReport(status="passed")),
        (None, None),
    ],
    ids=["block_elsewhere", "warning", "passed", "no_reports"],
)
def test_nothing_on_the_path_never_refuses(reports: tuple[Any, Any]) -> None:
    listing_edit.refuse_blocking(reports, PATHS)


def test_a_plain_seller_edit_never_refuses() -> None:
    # guard-must-fail: no paths, so even a blocking search-terms item saves as before (V1)
    listing_edit.refuse_blocking((report("keywords.search_terms"), None), ())


async def test_the_apply_passes_the_search_terms_path(monkeypatch: pytest.MonkeyPatch) -> None:
    listing_id, version, set_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    listing = SimpleNamespace(id=listing_id, current_version_id=version, status="validated")
    the_set = SimpleNamespace(
        id=set_id,
        listing_id=listing_id,
        clusters=[{"kind": "primary", "terms": [{"term": "linen shirt", "relevance": "high"}]}],
    )
    old = SimpleNamespace(content=object(), keywords=ListingKeywords(search_terms=[]))

    async def _same(*_: Any) -> Any:
        return listing

    async def _set(*_: Any) -> Any:
        return the_set

    async def _none(*_: Any) -> Any:
        return None

    uow = SimpleNamespace(
        listings=SimpleNamespace(get_for_update=_same, get=_same),
        keyword_sets=SimpleNamespace(get=_set, latest=_set),
        listing_versions=SimpleNamespace(current=_none),
    )
    seen: dict[str, Any] = {}

    async def edit_content(*_: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(listing_edit, "edit_gate", lambda *_: None)
    monkeypatch.setattr(listing_edit, "edit_content", edit_content)
    monkeypatch.setattr(keywords, "previous_listing", lambda *_: old)
    out = await keywords.apply_terms(
        uow,  # type: ignore[arg-type]
        SimpleNamespace(user_id=uuid.uuid4()),  # type: ignore[arg-type]
        listing_id,
        keyword_set_id=set_id,
        based_on_version_id=version,
        terms=["linen shirt"],
    )
    assert out["added"] == ["linen shirt"]
    assert seen["refuse_paths"] == (keywords.SEARCH_TERMS,)
    assert seen["keywords"].search_terms == ["linen shirt"]
