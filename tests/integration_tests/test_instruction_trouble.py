"""Sequences at IB that must never lead to one order too many (design section 4.11).

Each one once made an earlier version send, cancel or report the wrong thing.
Under the design they all end the same way: no order follows by itself, and an
alarm stays, over the night and after the hours in which IB is asked, until
evidence or a person ends it.
"""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from quant_trading.broker.port import BrokerError
from quant_trading.instruction_broker.port import DailyBar, OrderEvent, Problem
from quant_trading.instructions.command import make_pass
from quant_trading.instructions.records import Kind
from quant_trading.instructions.store import Switch
from quant_trading.orders.planning import Side
from tests.simulation.instruction_broker import SimulatedReply, listed, whole
from tests.simulation.instruction_desk import (
    CLOSING,
    OPENING,
    STOCKS,
    Crash,
    Desk,
    at,
    closing_out,
    give,
    opened,
    order_pair,
    stays_wrong,
)
from tests.simulation.instructions import CONFIG, symbol

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

DAY = '2026-03-03'


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    """Return a desk with an empty ledger for sending."""
    made = Desk(tmp_path)
    made.begin()
    return made


@pytest.fixture
def waiting(desk: Desk) -> Desk:
    """Return a desk whose opening order waits at IB."""
    give(desk, **order_pair(last=DAY))
    assert desk.run(f'{DAY} 09:05') == []
    return desk


def run(desk: Desk, *moments: str) -> set[str]:
    """Make passes at these times of the day; return what the last one calls wrong."""
    for moment in moments:
        desk.run(f'{DAY} {moment}')
    return desk.wrong


# An order that IB does not show, or shows again


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_a_closing_order_that_vanishes_is_not_replaced(desk: Desk, side: str):
    """It can still trade, so a second one could turn the position around."""
    closing_out(desk, side)
    row = desk.market.row(CLOSING)
    desk.market.lose(CLOSING)
    assert run(desk, '10:00', '10:01', '10:12') == {'close-unverified'}
    desk.market.hidden.clear()
    assert run(desk, '10:13') == set()
    desk.market.lose(CLOSING)
    desk.market.fill(CLOSING, at(f'{DAY} 16:00'))
    assert row not in desk.market.working
    assert run(desk, '16:01') == set()
    assert desk.market.holdings[900] == 0
    assert len(desk.market.sent) == 2


def test_a_closing_order_that_stays_away_is_left_to_a_person(desk: Desk):
    """What fills afterwards is recorded. The person's look at IB ends it."""
    closing_out(desk)
    desk.market.lose(CLOSING)
    assert run(desk, '15:39') == {'close-unverified'}
    run(desk, '15:40')
    stays_wrong(desk, 'close-not-verified', sent=2)


def test_an_opening_that_vanishes_is_neither_repeated_nor_closed(waiting: Desk):
    """That IB shows it nowhere proves nothing."""
    waiting.market.lose(OPENING)
    assert run(waiting, '09:06', '09:41', '15:39') == {'opening-unclear'}
    run(waiting, '15:40')
    stays_wrong(waiting, 'opening-unclear', 'close-not-sent', sent=1)


def test_an_order_that_comes_back_after_its_end_goes_to_a_person(waiting: Desk):
    """A record that it was over and one that it works cannot both be true."""
    row = waiting.market.row(OPENING)
    waiting.market.end(OPENING)
    assert run(waiting, '09:31') == set()
    waiting.market.working.append(row)
    assert 'late-record' in run(waiting, '09:32')
    waiting.market.fill(OPENING, at(f'{DAY} 09:33'))
    run(waiting, '09:41')
    stays_wrong(waiting, 'late-record', sent=1)


@pytest.mark.parametrize('crash', ['before', 'after'])
def test_a_process_that_ends_around_an_order_does_not_repeat_it(desk: Desk, crash: str):
    """The order is in the ledger once it may have left. Whether it did is IB's to say."""
    give(desk)
    desk.market.crash = crash
    with pytest.raises(Crash):
        desk.run(f'{DAY} 09:05')
    wrong = run(desk, '09:06')
    assert len(desk.market.sent) == 1
    assert wrong == set()
    assert desk.results['a1']['timing']['open_in_time'] is True


def test_a_process_that_ends_before_a_message_arrives_leaves_an_alarm(desk: Desk):
    """The order never reached IB, which the program cannot know."""
    give(desk)
    with (
        patch.object(desk.market, '_reply', side_effect=Crash),
        pytest.raises(Crash),
    ):
        desk.run(f'{DAY} 09:05')
    desk.market.working.clear()
    assert run(desk, '09:06') == {'opening-unclear'}
    timing = desk.results['a1']['timing']
    assert timing['open_in_time'] is None
    assert desk.results['a1']['live_possible'] is None
    stays_wrong(desk, 'opening-unclear', sent=1)


# How much an order filled


@pytest.mark.parametrize('moment', ['09:31', '22:29'])
def test_an_end_without_a_count_proves_no_amount(waiting: Desk, moment: str):
    """No time makes it one, neither ten quiet minutes nor a night."""
    waiting.market.end(OPENING)
    ended = waiting.market.completed.pop()
    waiting.market.completed.append(replace(ended, filled_quantity=None))
    assert 'opening-unclear' in run(waiting, moment)
    waiting.market.next_day()
    waiting.run('2026-03-04 08:30')
    waiting.market.holdings[900] = 3
    waiting.run('2026-03-04 08:31')
    assert {'opening-unclear', 'position'} <= waiting.wrong
    stays_wrong(waiting, 'opening-unclear', sent=1)


def test_fills_that_show_after_an_end_without_a_count_are_not_closed(waiting: Desk):
    """Three shares show up later. That there are no more of them is not proven."""
    waiting.market.fill(OPENING, at(f'{DAY} 09:30'), 3)
    fills, waiting.market.fills = waiting.market.fills, []
    waiting.market.holdings.clear()
    waiting.market.end(OPENING)
    ended = waiting.market.completed.pop()
    waiting.market.completed.append(replace(ended, filled_quantity=None))
    run(waiting, '09:35')
    waiting.market.fills = fills
    waiting.market.holdings[900] = 3
    assert run(waiting, '09:36', '09:41') == {'opening-unclear'}
    stays_wrong(waiting, 'opening-unclear', sent=1)


@pytest.mark.parametrize('count', [0, 4])
def test_a_count_that_the_executions_exceed_goes_to_a_person(desk: Desk, count: int):
    """The two records contradict each other, and nothing is closed on either."""
    give(desk, **order_pair(last=DAY))
    desk.run(f'{DAY} 09:05')
    desk.market.fill(OPENING, at(f'{DAY} 09:30'))
    order = desk.market.completed.pop()
    desk.market.completed.append(
        replace(order, status='Cancelled', filled_quantity=count)
    )
    run(desk, '09:41')
    stays_wrong(desk, 'contradiction', sent=1)


def test_a_count_that_grows_after_the_end_goes_to_a_person(waiting: Desk):
    """The instruction was finished with nothing opened, and then three shares show."""
    waiting.market.end(OPENING)
    assert run(waiting, '09:31') == set()
    assert waiting.results['a1']['finished'] == 'nothing was opened'
    order = waiting.market.completed.pop()
    waiting.market.completed.append(replace(order, filled_quantity=3))
    assert 'late-record' in run(waiting, '09:41')
    assert waiting.results['a1']['finished'] is None
    stays_wrong(waiting, 'late-record', sent=1)


def test_an_execution_corrected_in_its_shares_freezes_its_stock(desk: Desk):
    """Nothing is closed for it, and nothing else is opened in the stock."""
    opened(desk)
    fill = desk.market.fills[0]
    fixed = replace(
        fill.execution, execution_id='0000.0001.02', quantity=2, cumulative_quantity=2
    )
    desk.market.fills = [replace(fill, execution=fixed)]
    assert 'contradiction' in run(desk, '09:41')
    give(desk, 'b1', **order_pair(opening='close'))
    run(desk, '09:46')
    assert desk.results['b1']['reason'] == 'a1 in the same stock is not finished'
    stays_wrong(desk, 'contradiction', sent=1)


def test_a_correction_of_the_price_alone_changes_nothing(desk: Desk):
    """The later revision counts, once."""
    opened(desk)
    fill = desk.market.fills[0]
    fixed = replace(fill.execution, execution_id='0000.0001.02', price=Decimal('49.9'))
    desk.market.fills.append(replace(fill, execution=fixed))
    assert run(desk, '09:41') == set()
    (row,) = desk.results['a1']['orders'][0]['fills']
    assert (row['shares'], row['price']) == (10, '49.9')


def test_a_working_count_and_a_later_end_without_one_leave_it_open(desk: Desk):
    """Four shares were counted while the order worked. More can have followed."""
    closing_out(desk)
    desk.market.fill(CLOSING, at(f'{DAY} 09:42'), 4, told=False)
    assert run(desk, '09:43') == set()
    desk.market.end(CLOSING)
    ended = desk.market.completed.pop()
    desk.market.completed.append(replace(ended, filled_quantity=None))
    assert run(desk, '09:44', '09:54', '10:30') == {'close-unverified'}
    run(desk, '15:40')
    stays_wrong(desk, 'close-not-verified', sent=2)


def test_a_partly_filled_closing_order_is_not_followed_by_another(desk: Desk):
    """What is left waits for a person, at the market or otherwise."""
    closing_out(desk)
    desk.market.fill(CLOSING, at(f'{DAY} 15:41'), 4)
    desk.market.end(CLOSING)
    run(desk, '15:42')
    stays_wrong(desk, 'close-not-filled', sent=2)
    assert desk.market.holdings[900] == 6


def test_an_order_that_fills_late_is_given_ten_minutes(desk: Desk):
    """Until then the order IB lists is in order. After it a person has to look."""
    closing_out(desk)
    assert run(desk, '16:09') == set()
    assert run(desk, '16:10') == {'close-not-filled'}
    stays_wrong(desk, 'close-not-filled', sent=2)


# Whose shares, and whose orders


def test_a_position_alone_is_never_taken_for_a_fill(waiting: Desk):
    """The opening ended with nothing. One share of the stock is somebody else's."""
    waiting.market.end(OPENING)
    waiting.market.holdings[900] = 1
    assert run(waiting, '09:31', '09:41', '09:52') == {'position'}
    stays_wrong(waiting, 'position', sent=1)


@pytest.mark.parametrize('held', [3, 11, 0, -10])
def test_a_position_that_is_not_what_the_fills_leave_stops_the_closing(
    desk: Desk, held: int
):
    """Fewer, more or opposite shares: the program sends nothing, not even a part."""
    opened(desk)
    desk.market.holdings[900] = held
    assert run(desk, '09:41', '10:00') == {'position', 'close-waits'}
    assert run(desk, '15:40') == {'position', 'close-not-sent'}
    stays_wrong(desk, 'position', 'close-not-sent', sent=1)


def test_a_position_that_agrees_again_within_the_window_is_closed(desk: Desk):
    """A later reading that is equal is the evidence that ends the alarm."""
    opened(desk)
    desk.market.holdings[900] = 0
    assert run(desk, '09:41') == {'position', 'close-waits'}
    desk.market.holdings[900] = 10
    assert run(desk, '09:42') == set()
    assert desk.market.refs == [CLOSING]


def test_a_position_that_changes_right_before_the_order_stops_it(desk: Desk):
    """The stock is read again for each order, and what that shows is what counts."""
    opened(desk)
    resolve = desk.market.resolve

    def change(symbol: str, primary_exchange: str, currency: str) -> Any:
        desk.market.holdings[900] = 5
        return resolve(symbol, primary_exchange, currency)

    with patch.object(desk.market, 'resolve', change):
        assert 'close-waits' in run(desk, '09:41')
    assert len(desk.market.sent) == 1


def test_a_position_that_goes_and_comes_back_gets_one_closing_order(desk: Desk):
    """Neither reading leads to a second order."""
    closing_out(desk)
    desk.market.holdings[900] = 0
    assert run(desk, '09:52') == {'position'}
    desk.market.holdings[900] = 10
    assert run(desk, '09:53') == set()
    desk.market.end(CLOSING)
    run(desk, '09:54', '15:50')
    stays_wrong(desk, 'close-not-filled', sent=2)


@pytest.mark.parametrize('moment', ['09:06', '09:40', '09:50'])
def test_an_order_of_somebody_else_in_the_stock_goes_to_a_person(
    desk: Desk, moment: str
):
    """It could close the shares as well. That it vanishes later proves nothing."""
    give(desk, **order_pair(last=DAY))
    desk.run(f'{DAY} 09:05')
    market = desk.market
    if moment != '09:06':
        market.fill(OPENING, at(f'{DAY} 09:30'))
        desk.run(f'{DAY} 09:31')
    if moment == '09:50':
        desk.run(f'{DAY} 09:41')
    market.foreign(900, side=Side.SELL)
    assert 'other-order' in run(desk, moment)
    market.hidden.add('by hand')
    sent = len(market.sent)
    run(desk, '09:51')
    stays_wrong(desk, 'other-order', sent=sent)


def test_an_order_that_cannot_be_read_counts_as_somebody_elses(desk: Desk):
    """In the stock it leaves the instruction to a person. In no stock it stops all."""
    opened(desk)
    give(desk, 'b1', symbol=symbol(0), **order_pair(opening='close'))
    desk.market.foreign(900)
    row = desk.market.working.pop()
    desk.market.working.append(replace(row, order=None))
    assert 'other-order' in run(desk, '09:41')
    desk.market.working = [replace(row, order=None, contract_id=0)]
    assert {'unreadable-order', 'not-opened'} <= run(desk, '09:45')
    assert len(desk.market.sent) == 1


def test_an_order_in_another_stock_stops_nothing(desk: Desk):
    """The account may trade other things."""
    opened(desk)
    desk.market.foreign(906)
    desk.market.holdings[907] = 5
    assert run(desk, '09:41') == set()
    assert CLOSING in desk.market.refs


@pytest.mark.parametrize('first', ['a1', 'b1'])
def test_two_instructions_never_share_a_position(desk: Desk, first: str):
    """The first one fills after its proven end, while the second holds the stock."""
    market = desk.market
    give(desk, **order_pair())
    desk.run(f'{DAY} 09:05')
    row = market.row(OPENING)
    market.end(OPENING)
    assert run(desk, '09:31') == set()
    give(desk, 'b1', **order_pair(opening='close'))
    assert run(desk, '09:46') == set()
    market.working.append(row)
    refs = [OPENING, 'pi-b1-o']
    for ref in refs if first == 'a1' else reversed(refs):
        market.fill(ref, at(f'{DAY} 16:00'))
    market.holdings[900] = 10
    run(desk, '16:01')
    assert {'late-record', 'position'} <= desk.wrong
    market.next_day()
    for moment in ('2026-03-05 09:41', '2026-03-05 09:42', '2026-03-05 15:40'):
        desk.run(moment)
        assert market.refs == []
    assert {'late-record', 'position', 'close-not-sent'} <= desk.wrong
    assert len(market.sent) == 2


# A record with our reference that is not ours


@pytest.mark.parametrize(
    'fields',
    [
        {'perm_id': 789, 'client_id': 99, 'order_id': 92},
        {'perm_id': 789},
        {'client_id': 99},
        {'order_id': 92},
        {'side': Side.BUY},
        {'quantity': 18},
        {'contract_id': 901},
    ],
)
@pytest.mark.parametrize('where', ['open', 'completed'])
def test_a_record_that_only_carries_our_reference_ends_and_claims_nothing(
    desk: Desk, fields: dict[str, Any], where: str
):
    """The instruction goes to a person. No cancel is sent for the other order either."""
    closing_out(desk)
    row = desk.market.row(CLOSING)
    other = replace(whole(row), **fields)
    if where == 'open':
        desk.market.working = [listed(other)]
    else:
        desk.market.working = []
        ended = replace(other, status='Cancelled', filled_quantity=0)
        desk.market.completed.append(ended)
    assert 'strange-order' in run(desk, '10:00')
    assert desk.orders()[1].proven is None
    desk.ask('--halt', '--reason', 'x')
    assert desk.market.cancelled == []
    stays_wrong(desk, 'strange-order', sent=2)


def test_an_execution_of_another_client_is_not_counted(waiting: Desk):
    """The reference alone does not make it a fill of ours."""
    waiting.market.fill(OPENING, at(f'{DAY} 09:30'))
    fill = waiting.market.fills[0]
    other = replace(fill.execution, client_id=99, perm_id=988, order_id=392)
    waiting.market.fills = [replace(fill, execution=other)]
    waiting.market.completed.clear()
    assert 'strange-order' in run(waiting, '09:41')
    assert waiting.orders()[0].fills == ()
    stays_wrong(waiting, 'strange-order', sent=1)


def test_a_completed_order_that_is_smaller_than_ours_is_not_ours(desk: Desk):
    """An order for three shares that filled does not end one for ten."""
    closing_out(desk)
    desk.market.end(CLOSING)
    ended = desk.market.completed.pop()
    desk.market.completed.append(
        replace(ended, status='Filled', quantity=3, filled_quantity=3)
    )
    desk.market.holdings[900] = 7
    assert {'strange-order', 'position'} <= run(desk, '09:45')
    stays_wrong(desk, 'strange-order', sent=2)


def test_a_completed_order_that_leaves_out_ids_is_told_by_the_permanent_one(
    desk: Desk,
):
    """IB may report neither the client id nor the order id nor the quantity there."""
    closing_out(desk)
    desk.market.fill(CLOSING, at(f'{DAY} 16:00'))
    ended = desk.market.completed.pop()
    desk.market.completed.append(replace(ended, client_id=0, order_id=0, quantity=0))
    assert run(desk, '16:01') == set()
    assert desk.results['a1']['finished'] == 'closed'


def test_a_person_can_end_what_a_strange_record_left(desk: Desk):
    """The record is still on IB's list of the day, and does not come up again."""
    give(desk)
    desk.run(f'{DAY} 09:05')
    desk.market.end(OPENING)
    ours = desk.market.completed[0]
    desk.market.completed.insert(0, replace(ours, perm_id=789, client_id=99))
    assert run(desk, '09:31') == {'strange-order'}
    assert desk.ask('--finish', 'a1', '--reason', 'looked')[0] == 0
    assert run(desk, '09:32', '10:00') == set()


def test_an_order_with_our_prefix_that_nobody_wrote_down_stops_the_openings(
    desk: Desk,
):
    """A ledger from a backup can lack it. Its reference is not repeated."""
    desk.market.foreign(906, ref='pi-lost-DU0000000')
    give(desk)
    assert run(desk, '09:05') == {'stranger', 'not-opened'}
    assert 'DU0000000' not in desk.config.heartbeat.read_text(encoding='utf-8')
    assert desk.ask('--acknowledge', '--reason', 'x')[0] == 0
    assert 'stranger' in run(desk, '09:06')
    desk.market.working.clear()
    assert 'stranger' in run(desk, '09:07')
    assert desk.ask('--acknowledge', '--reason', 'x')[0] == 0
    assert run(desk, '09:08') == set()
    assert desk.market.refs == [OPENING]


def test_a_completed_order_nobody_wrote_down_is_acknowledged_once(desk: Desk):
    """IB lists it all day. It can do nothing more, so it does not come up again."""
    desk.market.foreign(906, ref='pi-lost-o')
    desk.market.end('pi-lost-o')
    give(desk)
    assert 'stranger' in run(desk, '09:05')
    assert desk.ask('--acknowledge', '--reason', 'x')[0] == 0
    assert run(desk, '09:06') == set()
    assert desk.market.refs == [OPENING]


def test_a_stock_stays_frozen_until_a_person_has_seen_to_it(desk: Desk):
    """The share that belonged to nobody is gone from the list, which explains nothing."""
    desk.market.holdings[900] = 1
    give(desk)
    assert run(desk, '09:05') == {'stock'}
    desk.market.holdings.clear()
    give(desk, 'b1')
    assert run(desk, '09:06') == {'stock'}
    assert desk.results['b1']['decision'] == 'skipped'
    assert desk.ask('--acknowledge', '--reason', 'x')[0] == 0
    give(desk, 'c1')
    assert run(desk, '09:07') == set()
    assert desk.market.refs == ['pi-c1-o']


def test_an_order_without_a_permanent_id_is_told_by_both_of_its_ids(desk: Desk):
    """Nothing was heard of it, and then another client has an order like it."""
    give(desk)
    desk.market.responses[OPENING] = SimulatedReply((), arrived=True)
    desk.market.hidden.add(OPENING)
    assert run(desk, '09:05') == {'opening-unclear'}
    assert desk.orders()[0].perm_id == 0
    desk.market.hidden.clear()
    desk.market.change(OPENING, client_id=99)
    assert 'strange-order' in run(desk, '09:06')
    desk.market.change(OPENING, client_id=41)
    run(desk, '09:07')
    assert desk.orders()[0].perm_id == 1001


# What protects a position


@pytest.mark.parametrize(
    ('method', 'fields'),
    [
        ('change', {'order_type': 'LMT'}),
        ('change', {'time_in_force': 'GTC'}),
        ('change', {'status': 'PendingCancel'}),
        ('change', {'status': 'Inactive'}),
        ('alter', {'deactivated': True}),
        ('alter', {'why_held': None}),
        ('hold', {}),
    ],
    ids=['type', 'force', 'cancelling', 'inactive', 'deactivated', 'unsaid', 'held'],
)
def test_only_an_order_listed_as_it_was_sent_protects(
    desk: Desk, method: str, fields: dict[str, Any]
):
    """Anything else is an alarm at once and goes to a person at the last moment."""
    closing_out(desk)
    row = desk.market.row(CLOSING)
    getattr(desk.market, method)(CLOSING, **fields)
    assert run(desk, '10:00') == {'close-unverified'}
    changed, desk.market.working = desk.market.working, [row]
    assert run(desk, '10:01') == set()
    desk.market.working = changed
    run(desk, '15:41')
    stays_wrong(desk, 'close-unverified', 'close-not-verified', sent=2)


def test_an_accepted_order_that_is_not_listed_protects_nothing(desk: Desk):
    """The answer came, and the list is empty."""
    opened(desk)
    read = desk.market.open_orders

    def without() -> list[Any]:
        return [row for row in read() if row.order_ref != CLOSING]

    with patch.object(desk.market, 'open_orders', without):
        assert run(desk, '09:41', '09:42') == {'close-unverified'}
    assert run(desk, '09:43') == set()


def test_a_hold_does_not_end_because_a_row_does_not_speak_of_it(waiting: Desk):
    """Only a status without a hold says that IB let the order go."""
    waiting.market.hold(OPENING)
    assert run(waiting, '09:06') == set()
    waiting.market.alter(OPENING, why_held=None)
    run(waiting, '09:07')
    assert waiting.orders()[0].state == 'held'
    waiting.market.alter(OPENING, why_held='')
    run(waiting, '09:08')
    assert waiting.orders()[0].state == 'listed'
    waiting.market.hold(OPENING)
    run(waiting, '09:09')
    waiting.market.alter(OPENING, why_held=None)
    run(waiting, '09:20')
    assert len(waiting.market.cancelled) == 1


def test_a_hold_told_only_in_the_answer_counts(desk: Desk):
    """The list that follows says nothing of it."""
    opened(desk)
    held = OrderEvent(
        at(f'{DAY} 09:41'), 0, 0, 'PreSubmitted', None, error=Problem(404, 'x')
    )
    desk.market.responses[CLOSING] = SimulatedReply((held,))
    assert run(desk, '09:41') == {'close-unverified'}
    run(desk, '15:41')
    stays_wrong(desk, 'close-not-verified', sent=2)


def test_an_empty_field_ends_no_hold_that_was_never_in_it(desk: Desk):
    """The hold came as an error. IB may simply not send the field for this order."""
    held = OrderEvent(
        at(f'{DAY} 09:05'), 0, 0, 'PreSubmitted', '', error=Problem(404, 'x')
    )
    desk.market.responses[OPENING] = SimulatedReply((held,))
    give(desk, **order_pair('sell'))
    desk.lend(f'{DAY} 09:00')
    assert run(desk, '09:05', '09:19') == set()
    assert desk.orders()[0].state == 'held'
    run(desk, '09:20')
    assert len(desk.market.cancelled) == 1


def test_a_rejected_order_is_not_sent_again(desk: Desk):
    """A refusal is not a proven end with a count. The closing one goes to a person."""
    refused = OrderEvent(at(f'{DAY} 09:41'), 0, 0, error=Problem(201, 'x'))
    opened(desk)
    desk.market.responses[CLOSING] = SimulatedReply((refused,))
    assert run(desk, '09:41', '09:42', '15:39') == {'close-unverified'}
    stays_wrong(desk, 'close-unverified', sent=2)


# The account and the session


def nth(number: int, action: Callable[[], None], real: Callable[..., Any]) -> Any:
    """Run something right before the n-th call of a method."""
    calls: list[int] = []

    def called(*args: Any, **options: Any) -> Any:
        calls.append(1)
        if len(calls) == number:
            action()
        return real(*args, **options)

    return called


@pytest.mark.parametrize('trouble', ['lost', 'account'])
@pytest.mark.parametrize(
    'method', ['completed_orders', 'executions', 'positions', 'open_orders', 'place']
)
def test_a_session_in_doubt_ends_the_pass_and_every_write(
    waiting: Desk, method: str, trouble: str
):
    """Nothing is sent and nothing cancelled until a person has acknowledged it."""
    market = waiting.market
    give(waiting, 'b1', symbol=symbol(0))

    def spoil() -> None:
        if trouble == 'lost':
            market.lost = True
        else:
            market.account_matches = False

    broken = nth(1, spoil, getattr(market, method))
    with patch.object(market, method, broken):
        assert 'session' in run(waiting, '09:06')
    market.account_matches = True
    assert len(market.sent) == 1
    sessions = market.sessions
    waiting.ask('--halt', '--reason', 'x', when=f'{DAY} 09:07')
    assert market.sessions > sessions
    assert market.cancelled == []
    waiting.run(f'{DAY} 23:30')
    assert 'session' in waiting.wrong
    assert waiting.ask('--acknowledge', '--reason', 'looked')[0] == 0
    waiting.run(f'{DAY} 23:31')
    assert 'session' not in waiting.wrong
    assert len(market.cancelled) == 1


def test_a_session_that_breaks_at_the_very_end_counts_too(waiting: Desk):
    """All was read, and then IB says that data may be lost."""
    read = waiting.market.open_orders

    def last() -> list[Any]:
        rows = read()
        waiting.market.lost = True
        return rows

    with patch.object(waiting.market, 'open_orders', last):
        assert run(waiting, '09:06') == {'session'}


def test_a_session_that_breaks_after_the_first_cancel_sends_no_second(desk: Desk):
    """The pass does not connect again by itself."""
    for name, number in (('a1', 0), ('b1', 1)):
        give(desk, name, symbol=symbol(number))
    desk.run(f'{DAY} 09:05')
    cancel = desk.market.cancel

    def once(*args: Any, **options: Any) -> Any:
        reply = cancel(*args, **options)
        desk.market.lost = True
        return reply

    sessions = desk.market.sessions
    with patch.object(desk.market, 'cancel', once):
        desk.ask('--halt', '--reason', 'x', when=f'{DAY} 09:06')
    assert len(desk.market.cancelled) == 1
    assert desk.market.sessions == sessions + 1
    assert {'session', 'cancel-unconfirmed'} <= desk.wrong


def test_a_process_that_ends_after_a_lost_session_does_not_forget_it(waiting: Desk):
    """The alarm is in the ledger before anything else happens."""
    waiting.market.account_matches = False
    with (
        patch('quant_trading.instructions.run.Executor.keep_issues', side_effect=Crash),
        pytest.raises(Crash),
    ):
        waiting.run(f'{DAY} 09:06')
    waiting.market.account_matches = True
    give(waiting, 'b1', symbol=symbol(0))
    assert run(waiting, '09:07') == {'session'}
    assert len(waiting.market.sent) == 1


def test_a_persons_order_waits_for_the_acknowledgement_too(desk: Desk):
    """Looking is allowed, writing is not."""
    closing_out(desk)
    desk.market.end(CLOSING)
    desk.market.account_matches = False
    run(desk, '09:45')
    desk.market.account_matches = True
    order = ('--close', 'a1', '--shares', '10', '--reason', 'x')
    status, line = desk.ask(*order)
    assert (status, 'not acknowledged' in line) == (1, True)
    assert desk.ask('--acknowledge', '--reason', 'x')[0] == 0
    assert desk.ask(*order)[0] == 0


def test_a_persons_order_that_left_is_never_called_refused(desk: Desk):
    """The connection breaks right after it. Nobody must take that for not sent."""
    closing_out(desk)
    desk.market.end(CLOSING)
    run(desk, '09:45')
    place = desk.market.place

    def cut(*args: Any, **options: Any) -> Any:
        reply = place(*args, **options)
        desk.market.lost = True
        return reply

    with patch.object(desk.market, 'place', cut):
        status, line = desk.ask('--close', 'a1', '--shares', '10', '--reason', 'x')
    assert status == 1
    assert line.startswith('stopped: the order has left')
    assert len(desk.market.sent) == 3
    assert {'session', 'closed-by-person'} <= desk.wrong


# The last look


def at_the_check(desk: Desk, action: Callable[[], None]) -> None:
    """Do something after the account check of the next order."""
    desk.market.before_guard = action


def test_the_moment_that_was_checked_is_the_one_that_is_recorded(desk: Desk):
    """The clock is read once. A later reading past the cutoff decides nothing."""
    give(desk)
    desk.now = at(f'{DAY} 09:19:49')
    readings: list[int] = []

    def clock() -> Any:
        if readings:
            readings.append(1)
            if len(readings) == 4:
                desk.now = at(f'{DAY} 09:20:01')
        return desk.now

    at_the_check(desk, lambda: readings.append(1))
    make_pass(desk.config, replace(desk.tools, clock=clock))
    (request,) = desk.market.sent
    assert request.order_ref == OPENING
    order = desk.results['a1']['orders'][0]
    assert order['tried_at'] == '2026-03-03T09:19:49-05:00'
    assert desk.results['a1']['timing']['open_in_time'] is True


@pytest.mark.parametrize(
    ('moment', 'later', 'side'),
    [('09:19:49', '09:20:01', 'buy'), ('09:10:00', '09:09:59', 'buy')],
)
def test_an_opening_that_is_out_of_time_at_the_last_look_stays_here(
    desk: Desk, moment: str, later: str, side: str
):
    """Its time has passed, or the clock went back since the last reading."""
    give(desk, **order_pair(side))
    desk.now = at(f'{DAY} {moment}')

    def move() -> None:
        desk.now = at(f'{DAY} {later}')

    at_the_check(desk, move)
    make_pass(desk.config, desk.tools)
    assert desk.market.sent == []
    assert Kind.CLAIMED not in desk.kinds()


def test_a_borrow_list_that_grows_too_old_on_the_way_stops_the_order(desk: Desk):
    """Its age counts when the order leaves, and not when the list was read."""
    give(desk, **order_pair('sell'))
    desk.lend(f'{DAY} 08:35')

    def wait() -> None:
        desk.now += timedelta(seconds=2)

    at_the_check(desk, wait)
    assert run(desk, '09:05') == set()
    assert desk.market.sent == []
    assert desk.results['a1']['reason'] == 'the borrow list is too old'


def test_a_closing_order_that_is_out_of_time_at_the_last_look_stays_here(desk: Desk):
    """The auction's last moment has passed, so a person has to close it."""
    opened(desk)

    def wait() -> None:
        desk.now = at(f'{DAY} 15:40')

    at_the_check(desk, wait)
    run(desk, '15:39:59')
    stays_wrong(desk, 'close-not-sent', sent=1)


def test_a_fill_told_during_the_account_check_stops_the_closing_order(desk: Desk):
    """What IB says up to the last look is in the ledger the look goes by."""
    opened(desk)
    order = desk.market.completed[0]

    def tell() -> None:
        desk.market.received.append(
            OrderEvent(
                desk.now,
                order.client_id,
                order.order_id,
                'Cancelled',
                '',
                order.perm_id,
                Decimal(4),
            )
        )

    at_the_check(desk, tell)
    run(desk, '09:41')
    stays_wrong(desk, 'contradiction', sent=1)


def test_every_reading_of_the_clock_counts(desk: Desk):
    """One for the age of a list was past the cutoff, and the next was before it."""
    give(desk, **order_pair('sell'))
    desk.lend(f'{DAY} 09:00')
    desk.now = at(f'{DAY} 09:19:39')
    resolve, availability = desk.market.resolve, desk.market.availability

    def ahead(symbol: str, primary_exchange: str, currency: str) -> Any:
        desk.now = at(f'{DAY} 09:20:01')
        return resolve(symbol, primary_exchange, currency)

    def back(*args: Any, **options: Any) -> Any:
        desk.now = at(f'{DAY} 09:19:40')
        return availability(*args, **options)

    with (
        patch.object(desk.market, 'resolve', ahead),
        patch.object(desk.market, 'availability', back),
    ):
        make_pass(desk.config, desk.tools)
    assert desk.market.sent == []
    assert desk.wrong == {'clock'}
    assert run(desk, '09:19:50') == {'clock'}
    assert run(desk, '09:20:02') == set()
    assert desk.kinds() == [Kind.EXPIRED]


def test_a_clock_that_goes_back_ends_no_alarm(desk: Desk):
    """What was late does not become in time again."""
    opened(desk)
    desk.market.holdings[900] = 9
    assert run(desk, '09:41') == {'position', 'close-waits'}
    desk.market.holdings[900] = 10
    assert run(desk, '09:35') == {'position', 'close-waits', 'clock'}
    assert run(desk, '09:42') == set()
    assert len(desk.market.sent) == 2


# Alarms that must not vanish


def test_an_unreachable_gateway_stays_an_alarm_after_its_hours(waiting: Desk):
    """Neither the evening nor a weekend ends it. A look that sees everything does."""
    waiting.market.fill(OPENING, at(f'{DAY} 09:30'))
    waiting.market.port = 'refused the connection'
    assert 'gateway' in run(waiting, '15:51')
    for moment in (f'{DAY} 22:31', '2026-03-07 10:00', '2026-03-07 23:59'):
        waiting.run(moment)
        assert {'gateway', 'opening-unclear', 'close-not-sent'} <= waiting.wrong
    waiting.market.port = ''
    waiting.run('2026-03-09 10:00')
    assert waiting.wrong == {'close-not-sent'}


def test_a_verified_order_and_then_silence_goes_to_a_person(desk: Desk):
    """The order was seen in the morning, and IB cannot be asked any more."""
    closing_out(desk)
    desk.market.port = 'refused the connection'
    assert run(desk, '15:51') == {'gateway'}
    assert run(desk, '23:00') == {'gateway', 'close-not-filled'}


@pytest.mark.parametrize('name', ['account', 'records', 'session', 'gateway', 'clock'])
def test_no_instruction_can_end_an_alarm_of_the_system(desk: Desk, name: str):
    """An id is only ever compared with ids."""
    give(desk, name)
    desk.run(f'{DAY} 09:05')
    desk.market.account_matches = False
    run(desk, '09:06')
    desk.market.account_matches = True
    desk.market.end(f'pi-{name}-o')
    assert run(desk, '09:07') == {'session'}
    assert desk.results[name]['finished'] == 'nothing was opened'
    desk.ask('--finish', name, '--reason', 'x')
    assert run(desk, '09:08') == {'session'}


def test_a_record_that_cannot_be_read_stops_the_sending_and_no_cancel(desk: Desk):
    """What is missing is named as such. A stop still takes the opening back."""
    opened(desk)
    give(desk, 'b1', symbol=symbol(0), **order_pair(opening='close'))
    run(desk, '09:45')
    assert desk.market.refs == [CLOSING, 'pi-b1-o']
    give(desk, 'c1', symbol=symbol(1), **order_pair(opening='close'))
    broken = patch.object(
        desk.market, 'completed_orders', side_effect=BrokerError('unreadable')
    )
    with broken:
        assert run(desk, '09:46') == {'records'}
        assert desk.beat['checked'] is False
        assert len(desk.market.sent) == 3
        desk.ask('--halt', '--reason', 'x', when=f'{DAY} 09:47')
        assert len(desk.market.cancelled) == 1
        assert run(desk, '23:30') >= {'records'}


def test_a_price_of_zero_stops_neither_the_heartbeat_nor_the_results(desk: Desk):
    """It is not taken for a price, and one that got in spoils no other line."""
    closing_out(desk)
    desk.market.fill(CLOSING, at(f'{DAY} 16:00'))
    day = at(f'{DAY} 16:00').date()
    key = (STOCKS[0], 'TRADES')
    desk.market.bars[key] = [DailyBar(day, Decimal(0), None, None, Decimal(49), None)]
    assert run(desk, '16:11') == set()
    assert desk.results['a1']['missing'] == ['prices']
    with desk.ledger() as ledger:
        note = {'day': day.isoformat(), 'open': '0', 'close': 'nothing'}
        ledger.add_event('a1', Kind.PRICES, json.dumps(note), desk.now)
    before = desk.beat['at']
    assert run(desk, '16:30') == {'results'}
    assert desk.beat['at'] > before
    assert desk.results['a1'] == {'schema': 2, 'id': 'a1', 'failed': True}


# A clock and a calendar


@pytest.mark.parametrize(
    ('first', 'reference', 'send_by', 'last', 'later'),
    [
        ('2026-03-06', '2026-03-05', '15:30', '15:39', '2026-03-09 09:31'),
        ('2026-11-27', '2026-11-25', '12:40', '12:39', '2026-11-30 09:31'),
    ],
)
def test_nothing_is_made_up_for_on_a_later_day(
    desk: Desk, first: str, reference: str, send_by: str, last: str, later: str
):
    """Over a weekend and after an early close the position waits for a person."""
    pair = order_pair(first=first, last=first)
    pair['close']['send_by'] = at(f'{first} {send_by}').isoformat()
    give(desk, reference_day=reference, **pair)
    desk.run(f'{first} 09:05')
    desk.market.fill(OPENING, at(f'{first} 09:30'))
    desk.market.holdings[900] = 9
    desk.run(f'{first} {last}')
    assert desk.wrong == {'position', 'close-waits'}
    desk.market.holdings[900] = 10
    desk.run(at(f'{first} {last}') + timedelta(minutes=1))
    assert desk.wrong == {'close-not-sent'}
    desk.run(later)
    assert desk.wrong == {'close-not-sent'}
    assert len(desk.market.sent) == 1


def test_a_plan_that_was_missed_is_told_apart_from_the_auction(desk: Desk):
    """The file's moment is the plan. The auction's last one is what stops the order."""
    pair = order_pair(last=DAY)
    pair['close']['send_by'] = at(f'{DAY} 09:35').isoformat()
    give(desk, **pair)
    desk.run(f'{DAY} 09:05')
    desk.market.fill(OPENING, at(f'{DAY} 09:30'))
    assert run(desk, '09:41') == set()
    timing = desk.results['a1']['timing']
    assert timing['close_as_planned'] is False
    assert timing['close_in_auction_time'] is True


def test_a_stop_that_finds_no_order_is_no_success(waiting: Desk):
    """The list flickers right before the cancel. The alarm stays all the same."""
    read = waiting.market.open_orders
    calls: list[int] = []

    def flicker() -> list[Any]:
        calls.append(1)
        return [] if len(calls) == 1 else read()

    with patch.object(waiting.market, 'open_orders', flicker):
        assert waiting.ask('--halt', '--reason', 'x', when=f'{DAY} 09:11')[0] == 1
    assert waiting.wrong == {'cancel-unconfirmed'}
    assert (
        run(waiting, '09:12') == {'cancel-unconfirmed'}
        or run(waiting, '09:13') == set()
    )
    assert len(waiting.market.cancelled) == 1


def test_a_fill_that_beats_the_cancel_is_closed_when_it_is_proven(desk: Desk):
    """Three shares filled before the stop. They are closed, and nothing else is."""
    give(desk, **order_pair(last=DAY))
    desk.run(f'{DAY} 09:05')
    desk.market.fill(OPENING, at(f'{DAY} 09:30'), 3)
    race = OrderEvent(at(f'{DAY} 09:32'), 0, 0, 'Cancelled', '', filled=Decimal(3))
    desk.market.cancel_responses[OPENING] = SimulatedReply((race,))
    desk.ask('--halt', '--reason', 'x', when=f'{DAY} 09:32')
    assert run(desk, '09:41') == set()
    assert [request.shares for request in desk.market.sent] == [10, 3]


def test_a_changed_contract_is_not_closed(desk: Desk):
    """IB names another contract for the listing now."""
    opened(desk)
    desk.market.stocks = [replace(STOCKS[0], contract_id=950)]
    assert run(desk, '09:41') == {'close-waits'}
    run(desk, '15:40')
    stays_wrong(desk, 'close-not-sent', sent=1)


def test_a_switch_in_the_ledger_is_seen_by_the_last_look(tmp_path: Path):
    """Another process sets it between the claim's checks and the order."""
    desk = Desk(tmp_path, CONFIG)
    desk.begin()
    give(desk)

    def stop() -> None:
        with desk.ledger() as ledger:
            ledger.set_switch(Switch.HALT, 'now', desk.now)

    at_the_check(desk, stop)
    run(desk, '09:05')
    assert desk.market.sent == []
