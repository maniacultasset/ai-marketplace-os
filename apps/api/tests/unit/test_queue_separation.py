"""v2-2 T25 (AC16; D17 route B): health scans never starve drafting. The scan kinds run on their
own `scan` queue with its own worker slots; generation and the bulk draft driver stay on
`default`. Guard-must-fail: a policy table with `health_scan` on `default` fails the check."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from app.workers.policy import POLICIES
from app.workers.settings import QUEUE_CONCURRENCY
from mkos_schemas.enums import JobKind


def separated(policies: Mapping[JobKind, Any]) -> bool:
    scans = {policies[JobKind.HEALTH_SCAN].queue, policies[JobKind.MONITOR_PASS].queue}
    drafting = {policies[JobKind.LISTING_GENERATE].queue, policies[JobKind.BULK_IMPORT].queue}
    return scans == {"scan"} and drafting == {"default"}


def test_scans_and_drafting_are_on_separate_queues() -> None:
    assert separated(POLICIES)


def test_scan_queue_has_its_own_slots() -> None:
    queues = dict(QUEUE_CONCURRENCY)
    assert queues["scan"] >= 1 and queues["default"] >= 1
    assert [name for name, _ in QUEUE_CONCURRENCY].count("scan") == 1


def test_a_scan_on_default_fails_the_check() -> None:
    moved = dict(POLICIES)
    moved[JobKind.HEALTH_SCAN] = replace(POLICIES[JobKind.HEALTH_SCAN], queue="default")
    assert not separated(moved)
