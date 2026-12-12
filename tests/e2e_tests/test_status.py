"""The `status` command as a real process (design section 4.7).

It shows what the ledger and the run lock say of the account and changes
nothing. The week is the one of `test_rebalance`. All values are invented.
"""

import hashlib
from typing import TYPE_CHECKING

import pytest

from tests.e2e_tests.scenario import ACCOUNT, SPY, Scene, eastern, rising
from tests.e2e_tests.test_rebalance import (
    BATCH,
    FRIDAY,
    MONDAY,
    ORDER,
    SATURDAY,
    SHARES,
    open_market,
)
from tests.e2e_tests.test_resolve import never_sent

if TYPE_CHECKING:
    from pathlib import Path

FREE = 'status: the ledger holds nothing that blocks a new batch'


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene on the Saturday after a rising week: the rule says buy."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    return scene


def files(scene: Scene) -> dict[str, str]:
    """Return every file of the scene with a hash of its content."""
    return {
        str(path.relative_to(scene.folder)): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in sorted(scene.folder.rglob('*'))
        if path.is_file()
    }


def test_before_the_first_run_there_is_no_ledger_and_none_is_made(scene: Scene):
    """Nothing is created: no ledger, no folder, no lock file."""
    before = files(scene)

    ran = scene.run('status')

    assert ran.status == 0
    assert ran.output.splitlines() == [
        'mode: paper',
        'run lock: free',
        'status: there is no ledger yet, so nothing blocks a new batch',
    ]
    assert files(scene) == before
    assert not (scene.folder / 'state').exists()


def test_a_resting_order_is_shown_with_its_id_and_nothing_is_changed(scene: Scene):
    """The owner sees which order to cancel or resolve; IB is not asked."""
    assert scene.approve(BATCH).status == 0
    state = scene.ib
    state.failing = {'connect'}
    scene.change_ib(state)
    before = files(scene)

    ran = scene.run('status')

    assert ran.status == 0
    assert ran.output.splitlines() == [
        'mode: paper',
        'run lock: free',
        'kill switch: not set',
        (
            f'unfinished: {ORDER} is submitted, 0 of {SHARES} filled, buy of contract '
            f'{SPY}, fill session {MONDAY}'
        ),
        f'batch {BATCH} is sent, fill session {MONDAY}',
        'status: a new batch is blocked by 1 unfinished orders',
    ]
    assert files(scene) == before
    assert ACCOUNT not in ran.output


def test_a_closed_batch_that_owes_its_flex_comparison_blocks_nothing(scene: Scene):
    """The fill was settled from the API on its day; Flex has not been compared."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    assert scene.run('settle').status == 0

    ran = scene.run('status')

    assert ran.status == 0
    assert ran.output.splitlines()[2:] == [
        'kill switch: not set',
        f'owes its Flex comparison: batch {BATCH}, fill session {MONDAY}',
        FREE,
    ]


def test_the_kill_switch_and_an_open_difference_are_named_as_what_blocks(scene: Scene):
    """A difference is shown with its number, its time in Eastern time and its text."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    state = scene.ib
    state.positions[SPY] = SHARES + 1
    scene.change_ib(state)
    assert scene.run('settle').status == 1
    assert scene.run('kill', '--reason', 'looking into it').status == 0

    ran = scene.run('status')

    assert ran.status == 0
    assert ran.output.splitlines()[2:] == [
        'kill switch: set',
        f'batch {BATCH} is sent, fill session {MONDAY}',
        (
            f'open difference 1, since 2026-12-07 12:00 EST: instrument {SPY}: the ledger '
            f'holds {SHARES} and IB holds {SHARES + 1}'
        ),
        'status: a new batch is blocked by 1 open differences, the kill switch',
    ]


def test_an_order_that_never_left_is_shown_as_planned(scene: Scene):
    """The state is the ledger's; only `settle` asks IB what became of it."""
    never_sent(scene)

    ran = scene.run('status')

    assert f'unfinished: {ORDER} is planned, 0 of {SHARES} filled' in ran.output
    assert ran.last_line == 'status: a new batch is blocked by 1 unfinished orders'


def test_status_runs_beside_a_run_and_names_the_holder_of_the_lock(scene: Scene):
    """A run waits for the owner's approval and holds the lock; status does not wait."""
    waiting = scene.start_until_asked()
    try:
        ran = scene.run('status')
    finally:
        ended = scene.answer(waiting, 'no\n')

    assert ran.status == 0
    assert f'run lock: held by process {waiting.pid}' in ran.output
    assert f'batch {BATCH} is prepared, fill session {MONDAY}' in ran.output
    assert ran.last_line == FREE
    assert ended.status == 1


def test_a_mistake_in_the_strategy_does_not_hide_the_state(scene: Scene):
    """Only the account, the Gateway and the paths are read from the file."""
    assert scene.approve(BATCH).status == 0
    text = scene.config.read_text(encoding='utf-8')
    scene.config.write_text(text.replace('[strategy]', '[strategy]\nunknown = 1'))

    ran = scene.run('status')

    assert scene.run('settle').status == 2
    assert ran.status == 0
    assert ran.last_line == 'status: a new batch is blocked by 1 unfinished orders'


def test_a_file_that_is_no_ledger_ends_with_one_line_and_no_path(scene: Scene):
    """The ledger's own message names the file; the command does not."""
    ledger = scene.folder / 'state' / 'ledger.sqlite'
    ledger.parent.mkdir()
    ledger.write_text('not a ledger')

    ran = scene.run('status')

    assert ran.status == 1
    assert ran.last_line.startswith('stopped: the ledger cannot be opened: ')
    assert str(scene.folder) not in ran.output
    assert ledger.read_text() == 'not a ledger'


def test_a_configuration_that_cannot_be_read_is_wrong_usage(scene: Scene):
    """Without the paths there is nothing to show."""
    scene.config.write_text('mode = "paper"\n')

    ran = scene.run('status')

    assert ran.status == 2
    assert ran.last_line.startswith('usage: ')
    assert ran.output.count('\n') == 1
