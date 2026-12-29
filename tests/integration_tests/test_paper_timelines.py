"""Commands against messages in every order. A seed or a path is one timeline.

`Timeline` knows the truth when a command sends. A test fails if the command had
read something else, except in the cases that `Outcome.excused` names.
"""

from collections import Counter
from itertools import combinations
from typing import TYPE_CHECKING

import pytest

from tests.simulation.paper_timeline import (
    COMMANDS,
    OTHER,
    TARGET,
    Exhaustive,
    Scope,
    Seeded,
    Timeline,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests.simulation.paper_timeline import Outcome

type Layout = tuple[tuple[bool, int], ...]
ORDERS = [(own, contract) for own in (True, False) for contract in (TARGET, OTHER)]
SEEDS = 60
"""Random timelines for each command, layout and way the unasked list arrives."""


@pytest.fixture
def timeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Timeline:
    """Prepare the journals once for all timelines of a test."""
    return Timeline(tmp_path, monkeypatch)


def _layouts(command: str, *sizes: int) -> list[Layout]:
    """List the sets of working orders. A cancel needs its own order."""
    return [
        layout
        for size in sizes
        for layout in combinations(ORDERS, size)
        if command != 'cancel' or (True, OTHER) in layout
    ]


def _count(seen: Counter[str], result: Outcome, scope: Scope, name: object) -> None:
    """Fail with everything needed to play a wrong timeline again."""
    steps = '\n'.join(result.log)
    assert not result.wrong, f'{result.wrong}\n{scope}\n{name}\n{steps}'
    seen['timelines'] += 1
    if result.excused:
        seen[result.excused] += 1
    elif result.sent:
        seen['sent after a change' if result.changed else 'sent'] += 1
    elif result.changed:
        seen['refused after a change'] += 1


@pytest.mark.parametrize('command', COMMANDS)
@pytest.mark.parametrize('report', ['', 'status', 'execution', 'position', 'row'])
def test_every_timeline(timeline: Timeline, command: str, report: str):
    """Try one order, one change and one message in every possible order.

    The unasked list comes before the first request, as observed.
    """
    seen: Counter[str] = Counter()
    for layout in _layouts(command, 1):
        scope = Scope(
            command,
            layout,
            changes=1,
            reports=(report,) if report else (),
            early=True,
        )
        chooser = Exhaustive()
        for number, _ in enumerate(chooser.timelines()):
            _count(seen, timeline.play(scope, chooser), scope, f'path {number}')
    assert seen['refused after a change']
    assert seen['sent']


@pytest.mark.parametrize('command', COMMANDS)
@pytest.mark.parametrize('arrival', ['never', 'early', 'any time', 'lagging'])
def test_random_timelines(timeline: Timeline, command: str, arrival: str):
    """Mix up to two orders, two changes, all messages and a late unasked list."""
    seen: Counter[str] = Counter()
    for layout in _layouts(command, 1, 2):
        for seed in range(SEEDS):
            scope = Scope(
                command,
                layout,
                calm=seed % 16 + 1,
                lists=int(arrival != 'never'),
                early=arrival == 'early',
                lagging=arrival == 'lagging',
            )
            _count(seen, timeline.play(scope, Seeded(seed)), scope, f'seed {seed}')
    assert seen['refused after a change']
    assert seen['sent']
    if arrival != 'lagging':
        assert not seen['missing from late positions']


def test_silent_end_beside_a_late_list(timeline: Timeline):
    """Only the lists can show that the order to cancel is gone.

    An unasked row that comes late can hide it in one of them.
    """
    seen: Counter[str] = Counter()
    scope = Scope('cancel', ((True, OTHER),), changes=1, reports=(), calm=8)
    for seed in range(1000):
        _count(seen, timeline.play(scope, Seeded(seed)), scope, f'seed {seed}')
    assert seen['refused after a change']
    assert seen['sent']


@pytest.mark.parametrize('command', COMMANDS)
def test_unchanged_world(timeline: Timeline, command: str):
    """Orders that only wait stop nothing, unless another check must refuse."""
    for layout in _layouts(command, 1, 2):
        for seed in range(5):
            for lists in (0, 1):
                scope = Scope(
                    command, layout, changes=0, lists=lists, early=bool(lists)
                )
                result = timeline.play(scope, Seeded(seed))
                contracts = [contract for _, contract in layout]
                if command != 'cancel' and TARGET in contracts:
                    assert result.reason == 'working order on contract'
                elif command == 'open' and (False, OTHER) in layout:
                    assert result.reason == 'unidentified pending order'
                else:
                    assert result.sent, '\n'.join([result.reason, *result.log])
