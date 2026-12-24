"""Whole rebalances as real processes against the simulated IB (design section 11, layer 2).

Each run is `python -m tests.e2e_tests.command`, which calls the program's
own `main` with simulated ports. The weeks used: evaluation on Friday
2026-12-04 with the fill on Monday 2026-12-07, and evaluation on Friday
2026-12-11 with the fill on Monday 2026-12-14.
"""

import dataclasses
import signal
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.broker.port import BrokerOrder
from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run.config import load_config
from tests.e2e_tests.scenario import (
    ACCOUNT,
    QQQ,
    SPY,
    Scene,
    eastern,
    falling_week,
    rising,
)
from tests.e2e_tests.sim import (
    CRASH_STATUS,
    IB_STATE,
    FileClock,
    run_auction,
    sent_orders,
)
from tests.paper_tests.common import PaperOnlyError
from tests.paper_tests.recovery import replay
from tests.simulation.broker import SimulatedBroker

if TYPE_CHECKING:
    from pathlib import Path

    from quant_trading.broker.port import BrokerExecution

FRIDAY, SATURDAY, MONDAY = date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 7)
NEXT_FRIDAY, NEXT_SATURDAY = date(2026, 12, 11), date(2026, 12, 12)
NEXT_MONDAY = date(2026, 12, 14)
BATCH = 'qt-paper-20261204-1'
ORDER = f'{BATCH}-1'
SHARES = 46
"""20,000 of capital at 430.00 with a buffer of 0.5%, rounded down."""
OPEN = Decimal('431.00')


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene on the Saturday after a rising week: the rule says buy."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    return scene


def order_state(scene: Scene, reference: str = ORDER) -> tuple[OrderState | None, int]:
    """Return an order's state and filled quantity from the ledger."""
    ledger = scene.ledger()
    try:
        record = ledger.order(reference)
        return record.state, record.filled_quantity
    finally:
        ledger.close()


def batch_state(scene: Scene, batch: str = BATCH) -> BatchState:
    """Return a batch's state from the ledger."""
    ledger = scene.ledger()
    try:
        return ledger.batch(batch).state
    finally:
        ledger.close()


def open_market(
    scene: Scene, day: date = MONDAY, *, fills: dict[str, int] | None = None
) -> None:
    """Run the opening auction of a day and move the clock to its noon."""
    run_auction(scene.sim, at=eastern(day, '09:30'), price=OPEN, fills=fills)
    scene.set_clock(eastern(day, '12:00'))


def test_a_buy_and_a_sell_are_each_closed_by_a_later_run(scene: Scene):
    """The first scenario of layer 2: two weeks, each sent in one run and settled in a later one."""
    sent = scene.approve(BATCH)
    assert (sent.status, sent.last_line) == (
        0,
        f'sent: batch {BATCH}, 1 orders acknowledged',
    )
    assert order_state(scene) == (OrderState.SUBMITTED, 0)
    state = scene.folder / 'state'
    for private in (state / 'ledger.sqlite', state / 'reports' / f'{BATCH}.md'):
        assert private.stat().st_mode & 0o077 == 0

    resting = scene.run()
    assert resting.status == 1
    assert 'rests at IB' in resting.last_line

    open_market(scene)
    settled = scene.run()
    assert settled.status == 0
    assert f'closed batch {BATCH}' in settled.output
    assert 'has passed' in settled.last_line
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.CLOSED
    scene.check_rules()

    scene.set_closes(falling_week(rising(FRIDAY), NEXT_FRIDAY))
    scene.set_clock(eastern(NEXT_SATURDAY, '12:00'))
    sell = 'qt-paper-20261211-1'
    assert scene.approve(sell).status == 0
    assert '| sell | 46 |' in scene.report(sell)
    assert 'days compared with the last snapshot' in scene.report(sell)
    open_market(scene, NEXT_MONDAY)
    assert scene.run().status == 0
    assert order_state(scene, f'{sell}-1') == (OrderState.FILLED, SHARES)
    assert scene.ib.positions == {SPY: 0}
    scene.check_rules()
    assert [line['side'] for line in sent_orders(scene.sim)] == ['buy', 'sell']


def test_a_week_without_orders_asks_nothing_and_keeps_its_report(scene: Scene):
    """A batch without an order ends as no_orders with a report and no question."""
    scene.set_closes(falling_week(rising(date(2026, 11, 27)), FRIDAY))

    ran = scene.run()

    assert ran.status == 0
    assert ran.last_line.startswith(f'nothing to do: batch {BATCH} has no order')
    assert 'approve' not in ran.output
    assert batch_state(scene) is BatchState.NO_ORDERS
    assert 'not above' in scene.report(BATCH)
    assert sent_orders(scene.sim) == []


@pytest.mark.parametrize('answer', ['no\n', '', 'yes\n', 'qt-paper-20261204-2\n'])
def test_anything_but_the_batch_id_rejects(scene: Scene, answer: str):
    """Only the batch id approves; another text and the end of input reject."""
    ran = scene.run(answers=answer)

    assert ran.status == 1
    assert ran.last_line == f'rejected: batch {BATCH}'
    assert batch_state(scene) is BatchState.REJECTED
    assert 'rejected at' in scene.report(BATCH)
    assert sent_orders(scene.sim) == []


def test_a_run_after_the_cutoff_prepares_no_batch(scene: Scene):
    """At the moment of the cutoff the rebalance is skipped (O6)."""
    scene.set_clock(eastern(MONDAY, '09:28'))

    ran = scene.run()

    assert ran.status == 0
    assert 'has passed, so no batch is prepared' in ran.last_line
    ledger = scene.ledger()
    assert ledger.batches_on(ACCOUNT, FRIDAY) == []
    ledger.close()


def test_an_approval_too_near_the_cutoff_sends_nothing(scene: Scene):
    """An approval expires: within the send margin of the cutoff the batch is skipped."""
    scene.set_clock(eastern(MONDAY, '09:00'))
    waiting = scene.start_until_asked()
    scene.set_clock(eastern(MONDAY, '09:27:45'))

    ran = scene.answer(waiting, f'{BATCH}\n')

    assert ran.status == 1
    assert ran.last_line.startswith(f'skipped: batch {BATCH}')
    assert batch_state(scene) is BatchState.SKIPPED
    assert sent_orders(scene.sim) == []


def test_an_account_that_changed_after_the_approval_stops_the_batch(scene: Scene):
    """Step f recomputes from a second reading and refuses a difference."""
    waiting = scene.start_until_asked()
    state = scene.ib
    state.positions[SPY] = 10
    scene.change_ib(state)

    ran = scene.answer(waiting, f'{BATCH}\n')

    assert ran.status == 1
    assert 'differ from the approved ones' in ran.last_line
    assert batch_state(scene) is BatchState.STOPPED
    assert 'differ from the approved ones' in scene.report(BATCH)
    assert sent_orders(scene.sim) == []


def test_a_position_the_ledger_does_not_know_stops_new_batches(scene: Scene):
    """A reconciliation difference is recorded once and stops every run until it is closed."""
    state = scene.ib
    state.positions[SPY] = 10
    scene.change_ib(state)

    first, second = scene.run(), scene.run()

    assert (first.status, second.status) == (1, 1)
    assert 'the ledger holds 0 and IB holds 10' in first.output
    assert first.last_line == 'stopped: a reconciliation difference is open'
    ledger = scene.ledger()
    assert len(ledger.open_differences(ACCOUNT)) == 1
    assert ledger.batches_on(ACCOUNT, FRIDAY) == []
    ledger.close()


def test_a_run_ended_before_sending_never_sends_its_order(scene: Scene):
    """The crash drill, first half: planned and never sent is never resent."""
    scene.control(answer='crash_before_sending')
    assert scene.approve(BATCH).status == CRASH_STATUS
    assert order_state(scene) == (OrderState.PLANNED, 0)
    scene.control()

    again = scene.run()
    assert again.status == 1
    assert f'unfinished: {ORDER} is submit_unknown' in again.output

    open_market(scene)
    later = scene.run()
    # Without the Flex query nothing covers the session of an order IB never saw.
    assert later.status == 1
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)
    assert sent_orders(scene.sim) == []
    scene.check_rules(settled=False)


def test_a_run_ended_after_sending_is_settled_from_ibs_record(scene: Scene):
    """The crash drill, second half: the order is at IB and recovery finds it there."""
    scene.control(answer='crash_after_sending')
    assert scene.approve(BATCH).status == CRASH_STATUS
    assert order_state(scene) == (OrderState.PLANNED, 0)
    scene.control()

    again = scene.run()
    assert again.status == 1
    assert order_state(scene) == (OrderState.SUBMITTED, 0)
    ledger = scene.ledger()
    assert ledger.order(ORDER).venue_order_id == 'PERM-900001'
    ledger.close()

    open_market(scene)
    assert scene.run().status == 0
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert len(sent_orders(scene.sim)) == 1
    scene.check_rules()


def test_a_fill_seen_before_the_completed_order_after_a_crash(scene: Scene):
    """Keep the execution once and wait for IB to confirm the order's final state."""
    scene.control(answer='crash_after_sending')
    assert scene.approve(BATCH).status == CRASH_STATUS
    scene.control()
    open_market(scene)
    state = scene.ib
    completed = state.completed_orders.pop()
    scene.change_ib(state)

    for command in ('settle', 'run'):
        assert scene.run(command).status == 1
        assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, SHARES)
        assert batch_state(scene) is BatchState.SENT

    state.completed_orders.append(completed)
    scene.change_ib(state)
    assert scene.run('settle').status == 0
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.CLOSED
    ledger = scene.ledger()
    try:
        assert [fill.execution_id for fill in ledger.fills(ORDER)] == [
            state.executions[0].execution_id
        ]
    finally:
        ledger.close()
    assert len(sent_orders(scene.sim)) == 1
    scene.check_rules()


def test_replay_needs_broker_evidence_even_when_the_ledger_has_the_fill(scene: Scene):
    """The original fill must never supply the missing evidence in the replay."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    assert scene.run('settle').status == 0
    config = load_config(scene.config)
    original = config.paths.ledger.read_bytes()
    broker = SimulatedBroker(scene.sim / IB_STATE, ACCOUNT)
    clock = FileClock(scene.sim)
    replay(config, broker, clock)

    state = scene.ib
    state.completed_orders.clear()
    state.executions.clear()
    scene.change_ib(state)
    with pytest.raises(PaperOnlyError, match=r'submit_unknown.*matching executions: 0'):
        replay(config, broker, clock)
    assert config.paths.ledger.read_bytes() == original


def test_the_kill_switch_stops_a_run_until_it_is_cleared(scene: Scene):
    """With the flag set the next run sends nothing; after clearing it proceeds."""
    assert scene.run('settle').status == 0
    ledger = scene.ledger()
    now = eastern(SATURDAY, '11:00')
    ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=now)
    ledger.close()

    stopped = scene.run()
    assert (stopped.status, stopped.last_line) == (1, 'stopped: the kill switch is set')
    assert sent_orders(scene.sim) == []

    ledger = scene.ledger()
    ledger.set_kill_switch(ACCOUNT, is_set=False, reason='drill over', at=now)
    ledger.close()
    assert scene.approve(BATCH).status == 0
    assert len(sent_orders(scene.sim)) == 1
    scene.check_rules(settled=False)


def test_the_kill_switch_set_after_the_approval_stops_the_batch(scene: Scene):
    """The flag is read again when the orders would be planned."""
    waiting = scene.start_until_asked()
    ledger = scene.ledger()
    ledger.set_kill_switch(
        ACCOUNT, is_set=True, reason='drill', at=eastern(SATURDAY, '12:00')
    )
    ledger.close()

    ran = scene.answer(waiting, f'{BATCH}\n')

    assert ran.status == 1
    assert batch_state(scene) is BatchState.STOPPED
    assert sent_orders(scene.sim) == []


def test_a_partial_fill_ends_expired_with_what_filled(scene: Scene):
    """A shortfall is not chased: the order ends expired with its fills."""
    assert scene.approve(BATCH).status == 0
    open_market(scene, fills={ORDER: 20})

    assert scene.run().status == 0

    assert order_state(scene) == (OrderState.EXPIRED, 20)
    assert batch_state(scene) is BatchState.CLOSED
    scene.check_rules()


def test_an_order_that_did_not_fill_ends_expired_and_owes_no_flex_comparison(
    scene: Scene,
):
    """A batch without a fill has nothing to compare with the Flex query."""
    assert scene.approve(BATCH).status == 0
    open_market(scene, fills={ORDER: 0})

    assert scene.run().status == 0

    assert order_state(scene) == (OrderState.EXPIRED, 0)
    ledger = scene.ledger()
    assert ledger.batches_owing_flex(ACCOUNT) == []
    ledger.close()
    scene.check_rules()


def test_a_corrected_fill_counts_once(scene: Scene):
    """A correction is the same execution again and does not double the fill."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    state = scene.ib
    first: BrokerExecution = state.executions[0]
    state.executions.append(
        dataclasses.replace(
            first,
            execution_id=first.execution_id.removesuffix('.01') + '.02',
            price=OPEN + Decimal('0.25'),
        )
    )
    scene.change_ib(state)

    assert scene.run().status == 0

    assert order_state(scene) == (OrderState.FILLED, SHARES)
    ledger = scene.ledger()
    assert len(ledger.fills(ORDER)) == 2
    ledger.close()
    scene.check_rules()


def test_a_denied_order_is_final_and_the_week_is_not_sent_again(scene: Scene):
    """A denial is final at once, and a sent week is not prepared a second time."""
    scene.control(answer='deny')
    denied = scene.approve(BATCH)
    assert denied.status == 1
    assert f'order {ORDER} was denied' in denied.last_line
    assert order_state(scene) == (OrderState.DENIED, 0)
    scene.control()

    again = scene.run()

    assert again.status == 0
    assert f'batch {BATCH} was already sent' in again.last_line
    assert batch_state(scene) is BatchState.CLOSED
    assert sent_orders(scene.sim) == []
    scene.check_rules()


def test_an_order_without_an_acknowledgment_is_found_at_ib_by_the_next_run(
    scene: Scene,
):
    """submit_unknown is settled by recovery, not by the run that sent."""
    scene.control(answer='no_answer_listed')
    lost = scene.approve(BATCH)
    assert lost.status == 1
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)
    scene.control()

    assert scene.run().status == 1
    assert order_state(scene) == (OrderState.SUBMITTED, 0)
    open_market(scene)
    assert scene.run().status == 0
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert len(sent_orders(scene.sim)) == 1
    scene.check_rules()


@pytest.mark.parametrize('how', ['start_fails', 'spoil_start'])
def test_a_node_that_does_not_start_stops_the_batch_and_a_rerun_prepares_another(
    scene: Scene, how: str
):
    """No order was planned, so a rerun before the cutoff may prepare a new batch.

    A start the submitter refuses as a mistake of the caller's, a
    `ValueError`, stops the batch like a node that fails to start.
    """
    scene.control(**{how: True})
    failed = scene.approve(BATCH)
    assert failed.status == 1
    assert failed.last_line.startswith(f'stopped: batch {BATCH}: ')
    assert 'Traceback' not in failed.output
    assert batch_state(scene) is BatchState.STOPPED
    scene.control()

    second = 'qt-paper-20261204-2'
    assert scene.approve(second).status == 0

    assert batch_state(scene, second) is BatchState.SENT
    assert [line['ref'] for line in sent_orders(scene.sim)] == [f'{second}-1']
    scene.check_rules(settled=False)


def test_a_failed_data_check_writes_a_run_report_and_stores_nothing(scene: Scene):
    """A failed download is never stored and never becomes a baseline."""
    closes = rising(FRIDAY)
    closes[FRIDAY] = closes[FRIDAY] * 2
    scene.set_closes(closes)

    ran = scene.run()

    assert ran.status == 1
    assert 'a data check failed' in ran.last_line
    state = scene.folder / 'state'
    assert list((state / 'snapshots').iterdir()) == []
    (report,) = (state / 'reports').iterdir()
    assert 'jump' in report.read_text(encoding='utf-8')
    ledger = scene.ledger()
    assert ledger.batches_on(ACCOUNT, FRIDAY) == []
    ledger.close()


@pytest.mark.parametrize(('answer', 'status'), [('yes', 0), ('no', 1)])
def test_a_new_dividend_step_without_yfinance_waits_for_the_owner(
    scene: Scene, answer: str, status: int
):
    """The owner is asked before the snapshots are stored, and the answer is kept."""
    closes = rising(FRIDAY)
    adjusted = {
        day: close
        if day == FRIDAY
        else (close * Decimal('0.99')).quantize(Decimal('0.000001'))
        for day, close in closes.items()
    }
    scene.set_closes(closes, adjusted=adjusted, yahoo=False)

    ran = scene.run(answers=f'{answer}\n{BATCH}\n')

    assert ran.status == status
    ledger = scene.ledger()
    (confirmation,) = ledger.confirmations(ACCOUNT)
    assert confirmation.confirmed is (answer == 'yes')
    assert confirmation.day == FRIDAY
    batches = ledger.batches_on(ACCOUNT, FRIDAY)
    ledger.close()
    if answer == 'yes':
        assert 'Confirmed by the owner' in scene.report(BATCH)
    else:
        assert batches == []
        assert list((scene.folder / 'state' / 'snapshots').iterdir()) == []


def test_a_fill_session_ib_lists_as_closed_stops_the_batch(scene: Scene):
    """The calendar check: no order is sent when IB disagrees about the fill session."""
    state = scene.ib
    hours = state.hours[SPY]
    state.hours[SPY] = dataclasses.replace(
        hours,
        liquid_hours=hours.liquid_hours.replace(
            '20261207:0930-20261207:1600', '20261207:CLOSED'
        ),
    )
    scene.change_ib(state)

    ran = scene.approve(BATCH)

    assert ran.status == 1
    assert 'IB lists 2026-12-07 as closed' in ran.last_line
    assert batch_state(scene) is BatchState.STOPPED
    assert sent_orders(scene.sim) == []


def test_a_second_run_stops_while_the_first_holds_the_run_lock(scene: Scene):
    """One run per account at a time."""
    waiting = scene.start_until_asked()

    second = scene.run()
    first = scene.answer(waiting, 'no\n')

    assert second.status == 1
    assert f"process {waiting.pid} holds the account's run lock" in second.last_line
    assert first.last_line == f'rejected: batch {BATCH}'


def test_a_manual_target_takes_any_session_and_is_marked(scene: Scene):
    """The owner's target replaces the rule's and the batch says so (O7)."""
    tuesday = date(2026, 12, 8)
    scene.set_closes(rising(tuesday))
    scene.set_clock(eastern(tuesday, '17:00'))
    batch = 'qt-paper-20261208-1'

    ran = scene.approve(batch, 'run', '--manual-target', f'{SPY}=3')

    assert ran.status == 0
    assert 'manual, set by the owner' in scene.report(batch)
    ledger = scene.ledger()
    assert ledger.batch(batch).manual
    assert ledger.batch(batch).fill_session == tuesday + timedelta(days=1)
    assert [target.strategy_id for target in ledger.targets(batch)] == ['manual']
    ledger.close()
    assert [line['quantity'] for line in sent_orders(scene.sim)] == [3]
    scene.check_rules(settled=False)


def test_a_manual_batch_names_one_instrument(scene: Scene):
    """Two targets could sell one and buy the other; the command takes one (owner)."""
    before = sorted(path.name for path in (scene.folder / 'state').rglob('*'))

    ran = scene.run('run', '--manual-target', f'{SPY}=0', '--manual-target', f'{QQQ}=3')

    assert (ran.status, ran.last_line) == (
        2,
        (
            'usage: --manual-target may be given once: a batch that sells one '
            'instrument and buys another can borrow when only the buy fills'
        ),
    )
    assert sorted(path.name for path in (scene.folder / 'state').rglob('*')) == before
    assert sent_orders(scene.sim) == []


def test_a_manual_buy_above_its_cap_is_blocked_and_shown(scene: Scene):
    """A blocked order is left out, listed with its reason, and not asked about."""
    ran = scene.run('run', '--manual-target', f'{SPY}=10')

    assert ran.status == 0
    assert batch_state(scene) is BatchState.NO_ORDERS
    assert 'not under the manual buy cap' in scene.report(BATCH)


def test_settle_closes_what_is_finished_and_prepares_nothing(scene: Scene):
    """The settle command does step a and stops there."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    scene.set_clock(eastern(NEXT_SATURDAY, '12:00'))
    scene.set_closes(rising(NEXT_FRIDAY))

    ran = scene.run('settle')

    assert (ran.status, ran.last_line) == (0, 'settled: nothing is left open')
    assert batch_state(scene) is BatchState.CLOSED
    scene.check_rules()
    ledger = scene.ledger()
    assert ledger.batches_on(ACCOUNT, NEXT_FRIDAY) == []
    ledger.close()


def test_wrong_usage_and_configuration_end_with_status_two(scene: Scene):
    """Status 2 is for usage and configuration, before anything is touched."""
    unknown = scene.run('run', '--manual-target', '999=1')
    scene.config.write_text(scene.config.read_text() + '\n[extra]\nkey = 1\n')
    extra = scene.run()

    assert (unknown.status, extra.status) == (2, 2)
    assert unknown.last_line.startswith('usage: instrument 999')
    assert 'unknown keys: extra' in extra.last_line


TUESDAY, WEDNESDAY = date(2026, 12, 8), date(2026, 12, 9)
PAIR = 'qt-paper-20261208-1'
SELL, BUY = f'{PAIR}-1', f'{PAIR}-2'
EXCHANGE = ('run', '--manual-target', f'{SPY}=0', '--manual-target', f'{QQQ}=3')
AFTER_CUTOFF = eastern(WEDNESDAY, '09:30').isoformat()


@pytest.fixture
def pair(tmp_path: Path) -> Scene:
    """Set a scene with two instruments, ten shares of the first held, on a Tuesday evening."""
    scene = Scene(tmp_path, second_instrument=True)
    scene.set_closes(rising(TUESDAY))
    scene.set_clock(eastern(TUESDAY, '17:00'))
    assert scene.run('settle').status == 0
    scene.hold(SPY, 10, eastern(TUESDAY, '16:30'))
    return scene


def test_a_sell_is_sent_before_a_buy_and_both_are_settled(pair: Scene):
    """Sells go first (section 4.2), and a later run closes the batch of two."""
    ran = pair.approve(PAIR, *EXCHANGE)
    assert (ran.status, ran.last_line) == (
        0,
        f'sent: batch {PAIR}, 2 orders acknowledged',
    )
    sent = sent_orders(pair.sim)
    assert [(line['ref'], line['side']) for line in sent] == [
        (SELL, 'sell'),
        (BUY, 'buy'),
    ]

    run_auction(pair.sim, at=eastern(WEDNESDAY, '09:30'), price=OPEN)
    pair.set_clock(eastern(WEDNESDAY, '12:00'))
    assert pair.run().status == 0

    assert order_state(pair, SELL) == (OrderState.FILLED, 10)
    assert order_state(pair, BUY) == (OrderState.FILLED, 3)
    assert batch_state(pair, PAIR) is BatchState.CLOSED
    pair.check_rules()


@pytest.mark.parametrize(
    ('asked', 'first', 'reached_ib'),
    [
        ({'answer': 'deny'}, OrderState.DENIED, 0),
        ({'answer': 'reject'}, OrderState.SUBMIT_UNKNOWN, 0),
        ({'answer': 'hold_inactive'}, OrderState.SUBMIT_UNKNOWN, 1),
        ({'answer': 'raise'}, OrderState.SUBMIT_UNKNOWN, 1),
        ({'answer': 'no_answer_listed'}, OrderState.SUBMIT_UNKNOWN, 1),
        ({'answer': 'no_answer_lost'}, OrderState.SUBMIT_UNKNOWN, 0),
        ({'answer': 'not an answer'}, OrderState.SUBMIT_UNKNOWN, 0),
        ({'clock_becomes': AFTER_CUTOFF}, OrderState.PLANNED, 0),
    ],
)
def test_nothing_is_sent_after_an_order_that_was_not_acknowledged(
    pair: Scene, asked: dict[str, str], first: OrderState, reached_ib: int
):
    """Any outcome but an acknowledgment stops the sending; the rest stays planned.

    The submitter's own errors count: a `ValueError` for a script it does not
    know leaves the order's fate unknown to the run. The last case lets the
    cutoff pass between the run's check and the submitter's.
    """
    pair.control(**asked, on_call=1)

    ran = pair.approve(PAIR, *EXCHANGE)

    assert ran.status == 1
    assert '0 of 2 orders were acknowledged' in ran.last_line
    assert 'Traceback' not in ran.output
    assert order_state(pair, SELL) == (first, 0)
    assert order_state(pair, BUY) == (OrderState.PLANNED, 0)
    assert [line['ref'] for line in sent_orders(pair.sim)] == [SELL][:reached_ib]
    pair.check_rules(settled=False)


def test_orders_the_submitter_held_back_wait_like_a_crash_before_sending(pair: Scene):
    """Not sent by the port: the batch is sent, its orders stay unfinished, none goes out."""
    pair.control(clock_becomes=AFTER_CUTOFF, on_call=1)
    assert pair.approve(PAIR, *EXCHANGE).status == 1
    pair.control()

    pair.set_clock(eastern(WEDNESDAY, '12:00'))
    later = pair.run()

    # Without the Flex query nothing covers the session of an order IB never saw.
    assert later.status == 1
    assert order_state(pair, SELL) == (OrderState.SUBMIT_UNKNOWN, 0)
    assert order_state(pair, BUY) == (OrderState.SUBMIT_UNKNOWN, 0)
    assert sent_orders(pair.sim) == []
    pair.check_rules(settled=False)


def test_the_kill_switch_set_between_two_orders_holds_the_second_back(pair: Scene):
    """The flag is read before every order, not once per batch."""
    pair.control(pause=True, on_call=1)
    paused = pair.approve_until_paused(PAIR, *EXCHANGE)
    ledger = pair.ledger()
    ledger.set_kill_switch(
        ACCOUNT, is_set=True, reason='drill', at=eastern(TUESDAY, '17:01')
    )
    ledger.close()

    ran = pair.resume(paused)

    assert (ran.status, ran.last_line) == (
        1,
        'stopped: the kill switch was set after 1 orders',
    )
    assert order_state(pair, SELL) == (OrderState.SUBMITTED, 0)
    assert order_state(pair, BUY) == (OrderState.PLANNED, 0)
    assert [line['ref'] for line in sent_orders(pair.sim)] == [SELL]
    pair.check_rules(settled=False)


def test_the_cutoff_passing_between_two_orders_holds_the_second_back(pair: Scene):
    """The clock is read before every order; what was not sent ends expired (4.3)."""
    pair.control(pause=True, on_call=1)
    paused = pair.approve_until_paused(PAIR, *EXCHANGE)
    pair.set_clock(eastern(WEDNESDAY, '09:28'))

    ran = pair.resume(paused)

    assert ran.status == 1
    assert ran.last_line == f'stopped: the cutoff passed after 1 orders of {PAIR}'
    assert order_state(pair, BUY) == (OrderState.PLANNED, 0)
    assert [line['ref'] for line in sent_orders(pair.sim)] == [SELL]
    pair.check_rules(settled=False)


def test_a_submitter_that_fails_to_stop_does_not_unsend_the_batch(pair: Scene):
    """Both orders were acknowledged, so the status stays 0 and the line says more."""
    pair.control(stop_fails=True)

    ran = pair.approve(PAIR, *EXCHANGE)

    assert ran.status == 0
    assert ran.last_line.endswith('the submitter did not stop cleanly (SubmitterError)')
    assert len(sent_orders(pair.sim)) == 2
    pair.check_rules(settled=False)


def test_shares_already_on_order_to_sell_are_not_sold_again(pair: Scene):
    """An exit that is working at IB leaves nothing to send: no sale beyond the position."""
    state = pair.ib
    state.open_orders.append(
        BrokerOrder('', 800001, 3, 0, SPY, Side.SELL, 10, 'MKT', 'DAY', 'Submitted', 0)
    )
    pair.change_ib(state)

    ran = pair.run('run', '--manual-target', f'{SPY}=0')

    assert ran.status == 0
    assert batch_state(pair, PAIR) is BatchState.NO_ORDERS
    assert sent_orders(pair.sim) == []


def test_a_settle_ended_half_way_is_finished_by_the_next_run(scene: Scene):
    """Each ledger change is one transaction, so a rerun picks up where it ended."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    scene.control(crash_on_read='positions')
    assert scene.run('settle').status == CRASH_STATUS
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.SENT
    scene.control()

    assert scene.run('settle').status == 0

    assert batch_state(scene) is BatchState.CLOSED
    scene.check_rules()


@pytest.mark.parametrize('read', ['executions', 'positions', 'daily_bars'])
def test_a_read_ib_does_not_answer_stops_the_run_with_one_line(scene: Scene, read: str):
    """A failed read is never an empty answer, and never a traceback."""
    state = scene.ib
    state.failing = {read}
    scene.change_ib(state)

    ran = scene.run()

    assert ran.status == 1
    assert ran.last_line == f'stopped: IB did not answer the request for {read} in time'
    assert 'Traceback' not in ran.output
    assert sent_orders(scene.sim) == []


def test_a_read_that_fails_after_the_approval_stops_the_batch(scene: Scene):
    """The batch is recorded as stopped and its report says why."""
    waiting = scene.start_until_asked()
    state = scene.ib
    state.failing = {'positions'}
    scene.change_ib(state)

    ran = scene.answer(waiting, f'{BATCH}\n')

    assert ran.status == 1
    assert batch_state(scene) is BatchState.STOPPED
    assert 'IB did not answer' in scene.report(BATCH)
    assert sent_orders(scene.sim) == []


def test_a_run_that_lost_its_lock_sends_nothing(scene: Scene):
    """Step f asks the kernel; a lock that is gone stops the batch."""
    lock = scene.folder / 'state' / 'locks' / f'{ACCOUNT}.lock'
    scene.control(lose_lock=str(lock))

    ran = scene.approve(BATCH)

    assert ran.status == 1
    assert 'no longer holds its run lock' in ran.last_line
    assert ACCOUNT not in ran.output
    assert ACCOUNT not in scene.report(BATCH)
    assert batch_state(scene) is BatchState.STOPPED
    assert sent_orders(scene.sim) == []


def test_an_interrupt_at_the_question_stops_the_batch(scene: Scene):
    """Control-C ends the run with its one line and leaves no batch waiting."""
    waiting = scene.start_until_asked()
    waiting.send_signal(signal.SIGINT)

    ran = scene.answer(waiting, '')

    assert ran.status == 1
    assert ran.output == f'\nstopped: batch {BATCH}: the run was interrupted\n'
    assert batch_state(scene) is BatchState.STOPPED


def test_a_ledger_file_that_is_not_a_ledger_ends_with_one_line(scene: Scene):
    """Whatever SQLite says of the file, the run shows one line and no path."""
    state = scene.folder / 'state'
    state.mkdir()
    (state / 'ledger.sqlite').write_bytes(
        b'not a database, but long enough to be read' * 50
    )

    ran = scene.run()

    assert ran.status == 1
    assert ran.output == 'stopped: the ledger cannot be opened: LedgerError\n'


def test_a_ledger_path_that_is_a_folder_ends_without_showing_the_path(scene: Scene):
    """The ledger's own message names the file; the screen shows only the kind."""
    (scene.folder / 'state' / 'ledger.sqlite').mkdir(parents=True)

    ran = scene.run()

    assert ran.status == 1
    assert ran.output.startswith('stopped: the ledger cannot be opened: ')
    assert ran.output.count('\n') == 1
    assert str(scene.folder) not in ran.output


@pytest.mark.parametrize(
    ('kind', 'stops'),
    [('LIVE', True), ('Live Individual', True), ('INDIVIDUAL', False), (None, False)],
)
def test_a_paper_run_stops_on_an_account_type_that_reads_as_live(
    scene: Scene, kind: str | None, *, stops: bool
):
    """The last paper check of section 9.1; IB may report another type, or none."""
    state = scene.ib
    state.summary = dataclasses.replace(state.summary, account_type=kind)
    scene.change_ib(state)

    ran = scene.approve(BATCH)

    if stops:
        assert ran.status == 1
        assert ran.last_line == (
            'stopped: the configuration says paper and IB reports an account type '
            'that reads as live'
        )
        ledger = scene.ledger()
        try:
            assert ledger.batches_on(ACCOUNT, FRIDAY) == []
        finally:
            ledger.close()
        assert sent_orders(scene.sim) == []
    else:
        assert ran.status == 0


@pytest.mark.parametrize('command', ['settle', 'run'])
def test_a_live_account_type_under_a_paper_file_changes_nothing(
    scene: Scene, command: str
):
    """The paper check comes before step a: the filled order is not even recorded."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    state = scene.ib
    state.summary = dataclasses.replace(state.summary, account_type='LIVE')
    scene.change_ib(state)

    ran = scene.run(command)

    assert ran.status == 1
    assert ran.last_line == (
        'stopped: the configuration says paper and IB reports an account type '
        'that reads as live'
    )
    assert order_state(scene) == (OrderState.SUBMITTED, 0)
    assert batch_state(scene) is BatchState.SENT


def test_an_account_in_another_currency_stops_the_run(scene: Scene):
    """Cash in yen is not compared with prices in dollars: nothing is prepared."""
    state = scene.ib
    state.summary = dataclasses.replace(state.summary, currency='JPY')
    scene.change_ib(state)

    ran = scene.approve(BATCH)

    assert ran.status == 1
    assert ran.last_line == (
        "stopped: IB reports the account's figures in JPY; the prices and limits "
        'are in USD, and the program does not convert'
    )
    ledger = scene.ledger()
    try:
        assert ledger.batches_on(ACCOUNT, FRIDAY) == []
    finally:
        ledger.close()
    assert sent_orders(scene.sim) == []


@pytest.mark.parametrize('filled', [None, 4])
def test_an_open_order_without_a_usable_filled_quantity_stops_the_run(
    scene: Scene, filled: int | None
):
    """What is still working is not known, so no order is computed from it."""
    state = scene.ib
    state.open_orders.append(
        BrokerOrder(
            '', 800001, 3, 0, SPY, Side.SELL, 3, 'MKT', 'DAY', 'Submitted', filled
        )
    )
    scene.change_ib(state)

    ran = scene.approve(BATCH)

    assert ran.status == 1
    assert ran.last_line == (
        f'stopped: IB lists an open order in instrument {SPY} without a usable '
        'filled quantity, so what is still working is not known'
    )
    assert sent_orders(scene.sim) == []


def set_terms(scene: Scene, order_type: str, time_in_force: str) -> None:
    """Give the scene's configuration other order terms."""
    text = scene.config.read_text()
    text = text.replace('order_type = "market"', f'order_type = "{order_type}"')
    text = text.replace(
        'time_in_force = "opening_auction"', f'time_in_force = "{time_in_force}"'
    )
    scene.config.write_text(text)


@pytest.mark.parametrize(
    ('order_type', 'time_in_force'),
    [('market', 'opening_auction'), ('market_on_close', 'day')],
)
def test_the_report_names_the_order_terms_the_owner_approves(
    scene: Scene, order_type: str, time_in_force: str
):
    """An auction order and a close order differ in when they fill; the report says which."""
    set_terms(scene, order_type, time_in_force)

    scene.approve(BATCH)

    ledger = scene.ledger()
    try:
        (order,) = ledger.orders(BATCH)
    finally:
        ledger.close()
    assert (order.terms.order_type, order.terms.time_in_force) == (
        order_type,
        time_in_force,
    )
    assert f'- Order terms: {order_type} with {time_in_force}' in scene.report(BATCH)


def test_a_market_order_for_the_day_is_not_sent_and_earlier_orders_still_settle(
    scene: Scene,
):
    """D5's fallback is not built: `run` settles what was sent earlier, then refuses it."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    set_terms(scene, 'market', 'day')

    ran = scene.run()

    assert ran.status == 2
    assert ran.last_line == (
        'usage: a market order for the day is not sent yet, because the run cannot '
        'stay until it is final; set strategy.time_in_force to opening_auction'
    )
    assert batch_state(scene) is BatchState.CLOSED
    assert len(sent_orders(scene.sim)) == 1
    settled = scene.run('settle')
    assert (settled.status, settled.last_line) == (0, 'settled: nothing is left open')


def test_an_empty_series_from_ib_stops_the_run_before_anything_is_stored(scene: Scene):
    """No bars is not a download: no snapshot, no batch, one line."""
    scene.control(empty_bars=True)

    ran = scene.run()

    assert ran.status == 1
    assert ran.last_line == f'stopped: IB returned an empty series for instrument {SPY}'
    assert 'Traceback' not in ran.output
    assert not list((scene.folder / 'state' / 'snapshots').glob('*.parquet'))


def test_without_a_reserve_the_capital_is_the_net_value_ib_reports(scene: Scene):
    """Interest owed counts, as it always did: 44 shares are wanted and cash is short.

    The reserve's rule leaves it out (section 4.2), and would buy 43 here.
    """
    state = scene.ib
    state.summary = dataclasses.replace(
        state.summary,
        total_cash=Decimal(19000),
        net_liquidation=Decimal(19060),
    )
    scene.change_ib(state)

    ran = scene.run()

    assert ran.last_line.startswith(f'nothing to do: batch {BATCH} has no order')
    ledger = scene.ledger()
    try:
        assert ledger.batch(BATCH).capital == Decimal(19060)
        assert [target.quantity for target in ledger.targets(BATCH)] == [44]
    finally:
        ledger.close()
    assert 'buy 44 of contract' in scene.report(BATCH)
    assert sent_orders(scene.sim) == []
