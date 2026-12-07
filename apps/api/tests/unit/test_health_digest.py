"""v2-3 T11 (AC6; D11): the scan input digest ignores `request_id` and nothing else."""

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
