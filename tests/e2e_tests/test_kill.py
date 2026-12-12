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
    assert f'cancel sent: {ORDER}' in killed.output
    assert open_refs(resting) == []
    assert switch_is_set(resting) is True

    stopped = resting.run()
    assert stopped.status == 1
    assert len(sent_orders(resting.sim)) == 1

    cleared = resting.run('clear', '--reason', 'drill over')
    assert (cleared.status, cleared.last_line) == (0, 'kill switch cleared')
    assert switch_is_set(resting) is False
    assert resting.run('settle').status == 0
    assert state_of(resting, ORDER) is OrderState.CANCELLED


def test_kill_ends_a_run_between_two_orders_and_says_what_is_not_settled(
    tmp_path: Path,
):
    """The run is ended by a signal; its unsent order keeps the kill unconfirmed."""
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
    assert killed.last_line.startswith('stopped: the kill switch is set, but')
    assert f'cancel sent: {SELL}' in killed.output
    assert f'not settled in the ledger: {BUY}' in killed.output
    assert open_refs(pair) == []
    assert switch_is_set(pair) is True
    assert [line['ref'] for line in sent_orders(pair.sim)] == [SELL]

    kept = pair.run('clear', '--reason', 'too early')
    assert (kept.status, kept.last_line) == (1, 'stopped: the kill switch stays set')
    assert switch_is_set(pair) is True


def test_an_order_ib_no_longer_takes_back_is_reported_as_still_listed(resting: Scene):
    """As after an auction's cutoff: the cancel is sent and the order stays."""
    state = resting.ib
    state.cancellations[ORDER] = TOO_LATE
    resting.change_ib(state)

    killed = resting.run('kill', '--reason', 'late')

    assert killed.status == 1
    assert f'still listed at IB: {ORDER}' in killed.output
    assert 'use the manual fallback' in killed.last_line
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
        f'cancelled: IB no longer lists order {ORDER}',
    )
    assert open_refs(resting) == []
    assert switch_is_set(resting) is False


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
