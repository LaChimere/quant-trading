"""The `status` command as a real process (design section 4.7).

It shows what the ledger and the run lock say of the account and changes
nothing. The week is the one of `test_rebalance`. All values are invented.
"""

import hashlib
import os
import sqlite3
from typing import TYPE_CHECKING

import pytest

from quant_trading.run.config import load_status_config
from quant_trading.run.lock import RunLock, lock_path
from quant_trading.run.status import BUSY, FREE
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
        'ledger: none yet',
        FREE,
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
        'status: blocked: 1 unfinished orders',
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
        'status: blocked: 1 open differences, the kill switch is set',
    ]


def test_an_order_that_never_left_is_shown_as_planned(scene: Scene):
    """The state is the ledger's; only `settle` asks IB what became of it."""
    never_sent(scene)

    ran = scene.run('status')

    assert ran.status == 0
    assert f'unfinished: {ORDER} is planned, 0 of {SHARES} filled' in ran.output
    assert ran.last_line == 'status: blocked: 1 unfinished orders'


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
    assert ran.last_line == (
        f'status: blocked: process {waiting.pid} holds the run lock'
    )
    assert ended.status == 1


def test_a_mistake_in_the_strategy_does_not_hide_the_state(scene: Scene):
    """Only the mode, the account and two paths are read from the file."""
    assert scene.approve(BATCH).status == 0
    text = scene.config.read_text(encoding='utf-8')
    text = text.replace('[strategy]', '[strategy]\nunknown = 1')
    text = text.replace('port = 4002', 'port = "none"')
    text = text.replace(
        'acknowledgment_timeout_seconds = 10', 'acknowledgment_timeout_seconds = 0'
    )
    scene.config.write_text(text)

    ran = scene.run('status')

    assert scene.run('settle').status == 2
    assert ran.status == 0
    assert ran.last_line == 'status: blocked: 1 unfinished orders'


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


def held_lock(scene: Scene) -> RunLock:
    """Take the account's run lock in this process, as a run would hold it."""
    config = load_status_config(scene.config)
    config.locks.mkdir(parents=True, exist_ok=True)
    return RunLock.acquire(lock_path(config.locks, ACCOUNT))


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads any folder')
def test_a_ledger_folder_that_cannot_be_read_is_not_taken_for_no_ledger(scene: Scene):
    """The ledger is there and holds a set kill switch; status must not say free."""
    scene.approve(BATCH)
    state = scene.folder / 'state'
    ledger = state / 'ledger.sqlite'
    vault = state / 'vault'
    vault.mkdir()
    ledger.rename(vault / 'ledger.sqlite')
    scene.config.write_text(
        scene.config.read_text().replace(
            'ledger = "state/ledger.sqlite"', 'ledger = "state/vault/ledger.sqlite"'
        )
    )
    vault.chmod(0)
    try:
        ran = scene.run('status')
    finally:
        vault.chmod(0o700)

    assert ran.status == 1
    assert ran.last_line == 'stopped: the ledger cannot be opened: PermissionError'


def test_a_held_lock_blocks_also_before_there_is_a_ledger(scene: Scene):
    """A run started now would stop on the lock, so the last line must not say free."""
    with held_lock(scene):
        ran = scene.run('status')
        run = scene.run()

    assert ran.status == 0
    assert ran.output.splitlines() == [
        'mode: paper',
        f'run lock: held by process {os.getpid()}',
        'ledger: none yet',
        f'status: blocked: process {os.getpid()} holds the run lock',
    ]
    assert (run.status, run.last_line) == (
        1,
        f"stopped: process {os.getpid()} holds the account's run lock",
    )


def test_the_lock_is_named_first_among_what_blocks(scene: Scene):
    """The lock, the order and the kill switch all block; each is in the last line."""
    assert scene.approve(BATCH).status == 0
    assert scene.run('kill', '--reason', 'looking into it').status in (0, 1)
    ledger = scene.ledger()
    try:
        killed = ledger.kill_switch_is_set(ACCOUNT)
        orders = len(ledger.unfinished_orders(ACCOUNT))
    finally:
        ledger.close()
    with held_lock(scene):
        ran = scene.run('status')

    expected = [f'process {os.getpid()} holds the run lock']
    expected += [f'{orders} unfinished orders'] if orders else []
    assert killed
    assert (
        ran.last_line
        == f'status: blocked: {", ".join(expected)}, the kill switch is set'
    )


def test_a_ledger_whose_lock_folder_is_gone_is_still_read(scene: Scene):
    """Nobody can hold a lock that has no file; the folder is not made again."""
    assert scene.approve(BATCH).status == 0
    locks = load_status_config(scene.config).locks
    for path in locks.iterdir():
        path.unlink()
    locks.rmdir()

    ran = scene.run('status')

    assert ran.status == 0
    assert 'run lock: free' in ran.output
    assert ran.last_line == 'status: blocked: 1 unfinished orders'
    assert not locks.exists()


def test_a_ledger_another_command_is_writing_is_busy_and_not_broken(scene: Scene):
    """The owner is told to try again, not that the ledger cannot be used."""
    assert scene.approve(BATCH).status == 0
    writer = sqlite3.connect(
        scene.folder / 'state' / 'ledger.sqlite', isolation_level=None
    )
    try:
        writer.execute('BEGIN EXCLUSIVE')
        ran = scene.run('status')
    finally:
        writer.close()

    assert (ran.status, ran.last_line) == (1, BUSY)
    assert scene.run('status').status == 0


def test_a_row_the_ledger_cannot_read_ends_with_one_line(scene: Scene):
    """The file is a ledger, and one of its rows is not what the ledger writes."""
    assert scene.approve(BATCH).status == 0
    writer = sqlite3.connect(scene.folder / 'state' / 'ledger.sqlite')
    writer.execute("UPDATE batch SET fill_session = 'some day'")
    writer.commit()
    writer.close()

    ran = scene.run('status')

    assert ran.status == 1
    assert ran.last_line == 'stopped: the ledger could not be read: ValueError'


def test_stored_text_cannot_draw_a_line_of_its_own(scene: Scene):
    """A difference's text with a line break and a control sequence stays one line."""
    assert scene.approve(BATCH).status == 0
    forged = f'x\n{FREE}\r\x1b[2Ky\tz'
    ledger = scene.ledger()
    try:
        ledger.open_difference(ACCOUNT, forged, at=eastern(SATURDAY, '13:00'))
    finally:
        ledger.close()

    ran = scene.run('status')

    lines = ran.output.splitlines()
    assert ran.status == 0
    assert lines[-2] == (
        f'open difference 1, since 2026-12-05 13:00 EST: x {FREE} [2Ky z'
    )
    assert lines[-1] == 'status: blocked: 1 unfinished orders, 1 open differences'
    assert '\x1b' not in ran.output
    assert len(lines) == 7
