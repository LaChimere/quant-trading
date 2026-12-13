"""The kill switch's commands as real processes (design sections 4.4 and 11, layer 2).

`kill`, `cancel` and `clear` are started like the runs, through
`python -m tests.e2e_tests.command`, with the simulated canceller over the
same simulated IB the runs use.
"""

import signal
from datetime import date
from typing import TYPE_CHECKING

import pytest

from quant_trading.orders.states import OrderState
from tests.e2e_tests.scenario import ACCOUNT, QQQ, SPY, Scene, eastern, rising
from tests.e2e_tests.sim import sent_orders
from tests.simulation.canceller import TOO_LATE

if TYPE_CHECKING:
    from pathlib import Path

FRIDAY, SATURDAY = date(2026, 12, 4), date(2026, 12, 5)
TUESDAY = date(2026, 12, 8)
BATCH = 'qt-paper-20261204-1'
ORDER = f'{BATCH}-1'
PAIR = 'qt-paper-20261208-1'
SELL, BUY = f'{PAIR}-1', f'{PAIR}-2'
EXCHANGE = ('run', '--manual-target', f'{SPY}=0', '--manual-target', f'{QQQ}=3')


def quick(scene: Scene) -> Scene:
    """Shorten the acknowledgment timeout, which the kill switch really waits for."""
    text = scene.config.read_text(encoding='utf-8')
    slow = 'acknowledgment_timeout_seconds = 10'
    assert slow in text
    scene.config.write_text(
        text.replace(slow, 'acknowledgment_timeout_seconds = 1'), encoding='utf-8'
    )
    return scene


@pytest.fixture
def resting(tmp_path: Path) -> Scene:
    """Set a scene whose one buy order was sent and rests at IB."""
    scene = quick(Scene(tmp_path))
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    assert scene.approve(BATCH).status == 0
    assert open_refs(scene) == [ORDER]
    return scene


def open_refs(scene: Scene) -> list[str]:
    """Return the references the simulated IB lists as open."""
    return [order.order_ref for order in scene.ib.open_orders]


def switch_is_set(scene: Scene) -> bool:
    """Read the account's kill switch from the ledger."""
    ledger = scene.ledger()
    try:
        return ledger.kill_switch_is_set(ACCOUNT)
    finally:
        ledger.close()


def state_of(scene: Scene, reference: str) -> OrderState | None:
    """Return an order's state from the ledger."""
    ledger = scene.ledger()
    try:
        return ledger.order(reference).state
    finally:
        ledger.close()


def test_the_drill_sets_the_flag_cancels_and_lets_a_run_go_on_after_clearing(
    resting: Scene,
):
    """Section 4.4's drill: nothing works at IB, the next run sends nothing, clearing frees it."""
    killed = resting.run('kill', '--reason', 'drill')

    assert (killed.status, killed.last_line) == (
        0,
        'kill switch set: no program order is working',
    )
    assert killed.output.splitlines()[:2] == [
        'the kill switch is set',
        'look 1: IB lists 1 program orders; 1 cancels sent so far',
    ]
    assert f'cancel sent: {ORDER}' in killed.output
    assert open_refs(resting) == []
    assert switch_is_set(resting) is True

    stopped = resting.run()
    assert stopped.status == 1
    assert len(sent_orders(resting.sim)) == 1

    cleared = resting.run('clear', '--reason', 'drill over')
    assert (cleared.status, cleared.last_line) == (0, 'kill switch cleared')
    assert switch_is_set(resting) is False
    again = resting.run('clear', '--reason', 'once more')
    assert (again.status, again.last_line) == (
        0,
        'the kill switch was not set; nothing was changed',
    )
    assert resting.run('settle').status == 0
    assert state_of(resting, ORDER) is OrderState.CANCELLED

    final = resting.run('cancel', '--order', ORDER)
    assert final.last_line == (
        f'not listed: IB does not list order {ORDER}, so no cancel was sent; '
        'the ledger holds it as cancelled'
    )


def test_kill_ends_a_run_between_two_orders_and_says_what_is_not_settled(
    tmp_path: Path,
):
    """The run is ended by a signal; its unsent order keeps the kill unconfirmed.

    The run waits between two orders, after the first was acknowledged. A
    run ended while one order is on its way to IB is not played here.
    """
    pair = quick(Scene(tmp_path, second_instrument=True))
    pair.set_closes(rising(TUESDAY))
    pair.set_clock(eastern(TUESDAY, '17:00'))
    assert pair.run('settle').status == 0
    pair.hold(SPY, 10, eastern(TUESDAY, '16:30'))
    pair.control(pause=True, on_call=1)
    paused = pair.approve_until_paused(PAIR, *EXCHANGE)

    killed = pair.run('kill')

    assert paused.wait(timeout=30) == -signal.SIGTERM
    assert killed.status == 1
    # IB lists nothing, so the next step is a run that settles, not a manual cancel.
    assert killed.last_line.endswith('are not settled; run settle, then clear')
    assert f'cancel sent: {SELL}' in killed.output
    assert f'not settled in the ledger: {BUY}' in killed.output
    assert open_refs(pair) == []
    assert switch_is_set(pair) is True
    assert [line['ref'] for line in sent_orders(pair.sim)] == [SELL]

    kept = pair.run('clear', '--reason', 'too early')
    assert (kept.status, kept.last_line) == (
        1,
        'stopped: nothing was cleared by this command; the kill switch is set',
    )
    assert switch_is_set(pair) is True


def test_an_order_ib_no_longer_takes_back_is_reported_as_still_listed(resting: Scene):
    """As after an auction's cutoff: the cancel is sent and the order stays."""
    state = resting.ib
    state.cancellations[ORDER] = TOO_LATE
    resting.change_ib(state)

    killed = resting.run('kill', '--reason', 'late')

    assert killed.status == 1
    assert f'still listed at IB: {ORDER}' in killed.output
    assert killed.last_line.endswith('cancel by hand as the manual fallback says')
    assert open_refs(resting) == [ORDER]

    kept = resting.run('clear', '--reason', 'hoping')
    assert kept.status == 1
    assert f'still listed at IB: {ORDER}' in kept.output


def test_cancel_takes_one_order_back_without_setting_the_flag(resting: Scene):
    """Only an order the ledger holds for the account can be named."""
    unknown = resting.run('cancel', '--order', 'qt-paper-20261204-9')
    assert unknown.status == 2
    assert unknown.last_line.startswith('usage: order qt-paper-20261204-9 is not')
    assert open_refs(resting) == [ORDER]

    cancelled = resting.run('cancel', '--order', ORDER)

    assert (cancelled.status, cancelled.last_line) == (
        0,
        f'cancel sent: IB no longer lists order {ORDER}',
    )
    assert open_refs(resting) == []
    assert switch_is_set(resting) is False

    again = resting.run('cancel', '--order', ORDER)
    assert again.status == 0
    assert again.last_line == (
        f'not listed: IB does not list order {ORDER}, so no cancel was sent; '
        'it may have filled or been cancelled already'
    )


def test_without_a_ledger_the_commands_do_nothing(tmp_path: Path):
    """No ledger, no program order to know; none is created."""
    scene = quick(Scene(tmp_path))

    killed = scene.run('kill')

    assert killed.status == 1
    assert killed.last_line.startswith('stopped: there is no ledger')
    assert not (tmp_path / 'state' / 'ledger.sqlite').exists()


def test_a_gateway_that_does_not_answer_leaves_the_kill_unconfirmed(resting: Scene):
    """The flag is set all the same, and what IB lists is reported as not known."""
    state = resting.ib
    state.failing = {'connect'}
    resting.change_ib(state)

    killed = resting.run('kill')

    assert killed.status == 1
    assert 'still listed at IB: not known' in killed.output
    assert 'problem: client id 17: ' in killed.output
    assert switch_is_set(resting) is True


def test_kill_cancels_although_the_run_lock_cannot_be_used(resting: Scene):
    """The flag is set first, and a lock folder that is no folder stops no cancel."""
    locks = resting.folder / 'state' / 'locks'
    locks.rename(resting.folder / 'state' / 'locks-moved')
    locks.write_text('in the way', encoding='utf-8')

    killed = resting.run('kill')

    assert killed.status == 1
    assert 'the run lock could not be used: NotADirectoryError' in killed.output
    assert f'cancel sent: {ORDER}' in killed.output
    assert open_refs(resting) == []
    assert switch_is_set(resting) is True


def test_a_mistake_elsewhere_in_the_configuration_does_not_stop_kill_or_cancel(
    resting: Scene,
):
    """They read the account, the Gateway, the paths and one timeout; clear reads all."""
    text = resting.config.read_text(encoding='utf-8')
    resting.config.write_text(
        text.replace('period_days = 30', 'period_days = 0\nsurprise = 1'),
        encoding='utf-8',
    )

    killed = resting.run('kill')
    cleared = resting.run('clear', '--reason', 'checked')

    assert (killed.status, open_refs(resting)) == (0, [])
    assert cleared.status == 2
    assert cleared.last_line.startswith('usage: ')
    assert switch_is_set(resting) is True


def test_kill_cancels_although_nobody_reads_what_it_shows(resting: Scene):
    """As in `kill | head -1`: a line that cannot be written stops no cancel."""
    process = resting.start('kill')
    assert process.stdout is not None
    assert process.stdin is not None
    process.stdout.close()
    process.stdin.close()

    process.wait(timeout=60)

    assert open_refs(resting) == []
    assert switch_is_set(resting) is True


def test_kill_sets_the_flag_although_the_gateways_settings_cannot_be_read(
    resting: Scene,
):
    """The flag needs the account and the ledger only; no cancel can be tried."""
    text = resting.config.read_text(encoding='utf-8')
    resting.config.write_text(
        text.replace('connect_seconds = 5', 'connect_seconds = 5\nsurprise = 1'),
        encoding='utf-8',
    )

    killed = resting.run('kill')

    assert killed.status == 2
    assert killed.last_line == (
        'usage: configuration.gateway has unknown keys: surprise; the kill '
        'switch is set, but no cancel was tried; cancel by hand as the manual '
        'fallback says'
    )
    assert switch_is_set(resting) is True
    assert open_refs(resting) == [ORDER]


def test_cancel_and_clear_name_a_run_lock_they_cannot_use(resting: Scene):
    """Neither does anything, and the last line says what was in the way."""
    locks = resting.folder / 'state' / 'locks'
    locks.rename(resting.folder / 'state' / 'locks-moved')
    locks.write_text('in the way', encoding='utf-8')

    cancelled = resting.run('cancel', '--order', ORDER)

    assert cancelled.status == 1
    assert cancelled.last_line == (
        'stopped: the run lock could not be used: NotADirectoryError; no cancel '
        'was sent'
    )
    assert open_refs(resting) == [ORDER]
