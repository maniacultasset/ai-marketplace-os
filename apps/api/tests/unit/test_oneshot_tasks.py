"""W4-V1: the one-shot runner's allow-list (`python -m app.workers.oneshot <task>`).

The V2 acceptance run's monitor leg runs `schedule_monitor_pass` once (MONITOR_ONCE), so it is
on the list beside the two token tasks; nothing else is. Each name runs the periodic body of the
same name, and the usage line names every task. An unknown task is exit 2 (its subprocess proof
is `tests/integration/test_periodic_marketplace.py::test_oneshot_rejects_unknown_task`).
"""

from __future__ import annotations

import pytest
from app.workers import oneshot, periodic


def test_the_allow_list_is_exactly_three_periodic_bodies() -> None:
    assert set(oneshot.TASKS) == {
        "refresh_marketplace_tokens",
        "prune_oauth_states",
        "schedule_monitor_pass",
    }
    for name, task in oneshot.TASKS.items():
        assert task is getattr(periodic, name), name


def test_usage_names_every_task() -> None:
    for name in oneshot.TASKS:
        assert name in oneshot.USAGE, name


@pytest.mark.parametrize("argv", [[], ["drop_everything"], ["schedule_monitor_pass", "--now"]])
def test_anything_else_is_exit_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert oneshot.main(argv) == 2
    assert "usage: python -m app.workers.oneshot" in capsys.readouterr().err
