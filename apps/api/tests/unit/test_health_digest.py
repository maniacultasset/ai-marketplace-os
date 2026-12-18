"""v2-3 T11 (AC6; D11): the scan input digest ignores `request_id` and nothing else.

W3C-15 (Q17): it covers the listing's category pack version, and a listing with none hashes as
before the version was wired in (`test_health_digest_pin.py` pins the bytes). The stored product
type definition's digest is not part of it: that waits for Ashish's answer to Q17 (proposed no)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from app.services.listing_health.store import input_digest
from mkos_schemas.health import EvaluateRequest

FIXTURE = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/EvaluateRequest.json"
BASE: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))


def req(**over: Any) -> EvaluateRequest:
    data: dict[str, Any] = copy.deepcopy(BASE)
    data.update(over)
    return EvaluateRequest.model_validate(data)


def test_request_id_and_clock_do_not_count() -> None:
    assert input_digest(req()) == input_digest(req(request_id="another-request-id"))
    assert input_digest(req()) == input_digest(req(as_of="2027-01-01T00:00:00Z"))
    assert len(input_digest(req())) == 32


def test_title_change_counts() -> None:
    listing = {**BASE["listing"], "title": "A different title"}
    assert input_digest(req(listing=listing)) != input_digest(req())


def test_checks_version_counts() -> None:
    assert input_digest(req(checks_version=BASE["checks_version"] + 1)) != input_digest(req())


def test_unicode_is_stable() -> None:
    listing = {**BASE["listing"], "title": "शुद्ध सूती कुर्ता"}
    assert input_digest(req(listing=listing)) == input_digest(req(listing=listing))


def test_dict_order_does_not_count() -> None:
    listing = dict(reversed(list(BASE["listing"].items())))
    assert input_digest(req(listing=listing)) == input_digest(req())


def test_w3c15_the_category_pack_version_counts() -> None:
    def packed(version: int | None) -> bytes:
        return input_digest(req(listing={**BASE["listing"], "category_pack_version": version}))

    assert len({packed(None), packed(1), packed(2)}) == 3
    assert packed(2) == packed(2)


def test_w3c15_no_pack_version_hashes_as_an_absent_one() -> None:
    absent = {k: v for k, v in BASE["listing"].items() if k != "category_pack_version"}
    with_null = {**BASE["listing"], "category_pack_version": None}
    assert input_digest(req(listing=absent)) == input_digest(req(listing=with_null))
    assert input_digest(req(listing=with_null)) == input_digest(req())
