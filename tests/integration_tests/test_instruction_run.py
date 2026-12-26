"""Carry out paper instructions against the simulated IB, pass by pass."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.broker.port import BrokerError, BrokerOrder
from quant_trading.instruction_broker.port import (
    Availability,
    DailyBar,
    OrderEvent,
    Problem,
    Timing,
    WorkingOrder,
)
from quant_trading.instructions.command import make_pass
from quant_trading.instructions.run import EVENING
from quant_trading.instructions.store import Kind, Step, Switch
from quant_trading.orders.planning import Side
from quant_trading.run.lock import RunLock, lock_path
from tests.simulation.instruction_broker import SimulatedReply
from tests.simulation.instruction_desk import (
    STOCKS,
    Crash,
    Desk,
    at,
    give,
    order_pair,
)
from tests.simulation.instructions import ACCOUNT, raw, symbol

if TYPE_CHECKING:
    from pathlib import Path

    from quant_trading.instruction_broker.port import Stock

CONTRACT = STOCKS[0].contract_id
OPEN, CLOSE, AGAIN = 'pi-a1-o', 'pi-a1-c1', 'pi-a1-c2'
DUE = '2026-03-03 09:05'
"""The good file's opening order goes to the open of March 3."""
FILLED = '2026-03-03 09:30'
LAST = '2026-03-05 '
"""The good file's closing order goes to the close of March 5."""


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    """Return a desk whose ledger exists."""
    desk = Desk(tmp_path)
    desk.begin()
    return desk


def opened(desk: Desk) -> None:
    """Open the good file's position and end March 3."""
    give(desk)
    desk.lend(DUE)
    assert desk.run(DUE) == []
    desk.market.fill(OPEN, at(FILLED))
    assert desk.run('2026-03-03 09:45') == []


def closing(desk: Desk) -> None:
    """Go to the last day and have the closing order out."""
    opened(desk)
    desk.market.next_day()
    assert desk.run(LAST + '09:41') == []
    assert desk.market.refs == [CLOSE]


# The whole way


@pytest.mark.parametrize('ending', ['open', 'close'])
@pytest.mark.parametrize('opening', ['open', 'close'])
@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_a_position_is_opened_and_closed_in_either_auction(
    desk: Desk, side: str, opening: str, ending: str
):
    """Eight pairs: each order is of either side and for either auction."""
    give(desk, **order_pair(side, opening, ending))
    due, fill = {
        'open': ('2026-03-03 09:05', '2026-03-03 09:30'),
        'close': ('2026-03-03 09:50', '2026-03-03 16:00'),
    }[opening]
    send, end = {
        'open': (LAST + '09:05', LAST + '09:30'),
        'close': (LAST + '09:41', LAST + '16:00'),
    }[ending]
    desk.lend(due)

    assert desk.run(due) == []
    assert desk.market.refs == [OPEN]
    desk.market.fill(OPEN, at(fill))
    assert desk.run(at(fill) + timedelta(minutes=1)) == []
    assert abs(desk.market.holdings[CONTRACT]) == 10
    desk.market.next_day()
    assert desk.run(at(send) - timedelta(minutes=1)) == []
    assert desk.market.refs == []
    assert desk.run(send) == []
    assert desk.market.refs == [CLOSE]
    assert desk.run(at(send) + timedelta(minutes=1)) == []
    desk.market.fill(CLOSE, at(end))
    assert desk.run(at(end) + timedelta(minutes=1)) == []

    first, last = desk.market.sent
    assert (first.side, first.timing) == (Side(side), Timing(opening))
    assert (last.side, last.timing) == (
        Side.SELL if side == 'buy' else Side.BUY,
        ending,
    )
    assert (first.shares, last.shares) == (10, 10)
    assert desk.market.holdings[CONTRACT] == 0
    assert desk.kinds()[-1] is Kind.FINISHED
    assert desk.results['a1']['finished'] == 'closed'


def test_a_position_can_be_closed_on_the_day_it_was_opened(desk: Desk):
    """The closing order goes out eleven minutes after the open."""
    opened_and_closed = order_pair(last='2026-03-03')
    give(desk, **opened_and_closed)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))

    desk.run('2026-03-03 09:40')
    assert desk.market.refs == []
    assert desk.run('2026-03-03 09:41') == []
    assert desk.market.refs == [CLOSE]


def test_nothing_to_do_opens_no_connection(desk: Desk):
    """Not before an order is due, and not while a position only waits."""
    give(desk)
    desk.run('2026-03-03 08:59')
    assert desk.market.sessions == 0
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))
    desk.run('2026-03-03 09:45')
    before = desk.market.sessions

    assert desk.run('2026-03-04 12:00') == []
    assert desk.run('2026-03-07 12:00') != []
    assert desk.market.sessions == before
    assert desk.beat['gateway'] == 'not needed'


# Opening


def test_an_opening_is_sent_once_whatever_happens_to_the_answer(desk: Desk):
    """No answer and no trace at IB: it is over, and never sent a second time."""
    desk.market.responses[OPEN] = SimulatedReply()
    give(desk)

    assert any('unknown' in text for text in desk.run(DUE))
    assert any('nowhere' in text for text in desk.run('2026-03-03 09:06'))
    desk.run('2026-03-03 09:08')
    desk.run('2026-03-03 09:15')
    assert desk.kinds() == [Kind.CLAIMED]
    assert desk.run('2026-03-03 09:41') == []

    assert len(desk.market.sent) == 1
    assert desk.kinds() == [Kind.CLAIMED, Kind.FINISHED]
    assert desk.results['a1']['finished'] == 'nothing was opened'


def test_an_opening_whose_answer_was_lost_is_found_again(desk: Desk):
    """It had arrived; the next connection lists it, and it is closed like any other."""
    desk.market.responses[OPEN] = SimulatedReply(
        transport_error='ConnectionError', arrived=True
    )
    give(desk)
    assert desk.run(DUE) == []

    assert desk.run('2026-03-03 09:06') == []
    desk.market.fill(OPEN, at(FILLED))
    desk.run('2026-03-03 09:45')
    desk.run(LAST + '09:41')

    assert [request.order_ref for request in desk.market.sent] == [OPEN, CLOSE]


@pytest.mark.parametrize('when', ['before', 'after'])
def test_a_process_that_ends_around_an_opening_does_not_repeat_it(
    desk: Desk, when: str
):
    """The claim is stored first. Whether the order arrived shows at IB."""
    give(desk)
    desk.market.crash = when
    with pytest.raises(Crash):
        desk.run(DUE)

    for minute in range(6, 20):
        desk.run(f'2026-03-03 09:{minute:02}')

    assert desk.market.refs == ([OPEN] if when == 'after' else [])
    assert len(desk.market.sent) == (when == 'after')
    assert desk.kinds()[0] is Kind.CLAIMED


def test_a_rejected_opening_stops_no_other(desk: Desk):
    """It ends without a position; the next one is sent in the same pass."""
    problem = OrderEvent(datetime.now(UTC), 17, 1, error=Problem(201, f'no {ACCOUNT}'))
    desk.market.responses[OPEN] = SimulatedReply((problem,))
    give(desk)
    give(desk, 'b1', symbol=symbol(0))

    alarms = desk.run(DUE)

    assert alarms == ['pi-a1-o: the order is rejected (errors 201)']
    assert desk.market.refs == ['pi-b1-o']
    desk.run('2026-03-03 09:06')
    assert desk.kinds()[-1] is Kind.FINISHED
    for path in (desk.config.heartbeat, desk.config.results):
        assert ACCOUNT not in path.read_text(encoding='utf-8')
    assert ACCOUNT not in ' '.join(desk.lines)


def test_an_opening_is_not_begun_without_time_to_send_it(desk: Desk):
    """One request may take ten seconds, so the last ten before `send_by` are not used."""
    give(desk)

    assert desk.run(at('2026-03-03 09:19') + timedelta(seconds=50)) == []
    assert desk.kinds() == []
    desk.run('2026-03-03 09:20')

    assert desk.kinds() == [Kind.EXPIRED]
    assert desk.market.sent == []


def test_a_partly_filled_opening_is_closed_for_what_it_filled(desk: Desk):
    """The rest is taken back five minutes after the auction."""
    give(desk)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), 4)
    desk.run('2026-03-03 09:31')
    assert desk.market.refs == [OPEN]
    desk.run('2026-03-03 09:35')
    assert desk.market.refs == []
    desk.market.next_day()

    assert desk.run(LAST + '09:41') == []
    assert desk.market.sent[-1].shares == 4


@pytest.mark.parametrize('why', ['position', 'order', 'other', 'limit'], ids=str)
def test_a_stock_that_is_in_use_or_too_much_is_skipped(desk: Desk, why: str):
    """A position, an order of anybody, another instruction, or a limit."""
    give(desk)
    if why == 'limit':
        give(desk, max_notional='5000', shares=21)
    if why == 'position':
        desk.market.holdings[CONTRACT] = -1
    if why == 'order':
        desk.market.working.append(
            WorkingOrder(
                BrokerOrder(
                    '', 5, 0, 0, CONTRACT, Side.BUY, 1, 'LMT', 'DAY', 'Submitted', 0
                ),
                None,
            )
        )
    if why == 'other':
        give(desk, 'a0')

    desk.run(DUE)

    assert desk.kinds()[-1] is Kind.SKIPPED
    assert OPEN not in desk.market.refs


# Borrowing


@pytest.mark.parametrize(
    ('list_', 'reason'),
    [
        ({'shares': 30}, None),
        ({'shares': 29}, 'too few shares can be borrowed'),
        ({'when': '2026-03-03 08:35'}, None),
        ({'when': '2026-03-03 08:34'}, 'the borrow list is too old'),
        ({'when': '2026-03-03 09:36'}, 'the borrow list is from the future'),
        ({'symbol': 'FAKEZZ'}, 'the stock is not on the borrow list'),
        ({'shares': '30'}, 'the borrow list cannot be used: its shares'),
        ({'fee_rate': 1.5}, 'the borrow list cannot be used: its fee rate'),
    ],
)
def test_an_order_that_sells_first_needs_shares_to_borrow(
    desk: Desk, list_: dict[str, Any], reason: str | None
):
    """Three times its shares, on a list no older than half an hour."""
    give(desk, **order_pair('sell'))
    when = str(list_.pop('when', DUE))
    desk.lend(when, **list_)

    desk.run(DUE)

    result = desk.results['a1']
    assert result['decision'] == ('claimed' if reason is None else 'skipped')
    assert result['reason'].startswith(reason or '')
    assert result['live_possible'] is (reason is None)


def test_a_missing_borrow_list_is_an_alarm_and_a_buy_needs_none(desk: Desk):
    """Something else writes the list and may have stopped."""
    give(desk, **order_pair('sell'))
    give(desk, 'b1', symbol=symbol(0))

    alarms = desk.run(DUE)

    assert any('the borrow list cannot be used' in text for text in alarms)
    assert desk.market.refs == ['pi-b1-o']


def test_a_restricted_stock_is_sent_and_marked(desk: Desk):
    """What IB's ticks say is kept as well; neither decides anything."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.write_list(
        desk.config.restricted_list,
        at(DUE).isoformat(),
        [{'symbol': 'FAKECO', 'triggered_at': '2026-03-02T10:00:00-05:00'}],
    )
    desk.market.borrow[STOCKS[0]] = Availability(1.2, 0.0, (Problem(354, 'x'),))

    assert desk.run(DUE) == []

    result = desk.results['a1']
    assert desk.market.refs == [OPEN]
    assert result['live_possible'] is False
    assert result['borrow']['restricted']['listed'] is True
    assert result['borrow']['ticks'] == {
        'shortable': 1.2,
        'shares': 0.0,
        'errors': [354],
    }


def test_an_unknown_restriction_leaves_the_judgement_open(desk: Desk):
    """The order is sent all the same."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.config.restricted_list.unlink()

    assert desk.run(DUE) == []
    assert desk.results['a1']['live_possible'] is None


def test_a_held_opening_is_taken_back_at_its_last_moment(desk: Desk):
    """The cancel counts once a new connection shows it."""
    event = OrderEvent(datetime.now(UTC), 17, 1, 'PreSubmitted', 'locate')
    desk.market.responses[OPEN] = SimulatedReply((event,))
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.run(DUE)
    desk.run('2026-03-03 09:19')
    assert desk.market.refs == [OPEN]

    assert desk.run('2026-03-03 09:20') == []

    assert desk.market.refs == []
    (order,) = desk.orders()
    kinds = [step.kind for step in order.steps]
    assert kinds == [Step.HELD, Step.CANCEL, Step.ENDED]
    assert desk.kinds()[-1] is Kind.FINISHED
    row = desk.results['a1']['orders'][0]
    assert (row['held'], row['held_seconds']) == (True, 930.0)


def test_a_hold_that_comes_late_is_heard_in_the_same_pass(desk: Desk):
    """The first answer may only say that the order arrived."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.market.late = [
        OrderEvent(datetime.now(UTC), 17, 1, error=Problem(404, 'x')),
        OrderEvent(datetime.now(UTC), 17, 1, 'PreSubmitted', 'locate'),
    ]

    desk.run(DUE)

    assert desk.orders()[0].steps[-1].kind is Step.HELD


def test_a_refused_cancel_is_raised_and_tried_again(desk: Desk):
    """The order may still fill, so somebody has to know."""
    refusal = OrderEvent(datetime.now(UTC), 17, 1, error=Problem(10148, 'x'))
    desk.market.cancel_responses[OPEN] = SimulatedReply((refusal,))
    give(desk)
    desk.run(DUE)
    desk.market.hold(OPEN)

    alarms = desk.run('2026-03-03 09:20')

    assert f'{OPEN}: IB refuses to cancel it' in alarms
    desk.market.cancel_responses.clear()
    assert desk.run('2026-03-03 09:25') == []
    assert desk.market.refs == []


# Closing


def test_a_closing_order_that_is_gone_is_replaced_after_two_looks(desk: Desk):
    """One look could fall between a fill and its report."""
    closing(desk)
    desk.market.lose(CLOSE)

    assert desk.run(LAST + '10:00')
    assert desk.run(at(LAST + '10:00') + timedelta(seconds=59))
    assert desk.orders()[-1].ended is None
    desk.run(LAST + '10:01')
    assert desk.run(LAST + '10:02') == []

    assert desk.market.refs == [AGAIN]
    assert desk.market.sent[-1].timing is Timing.CLOSE


@pytest.mark.parametrize('when', ['before', 'after'])
def test_a_process_that_ends_around_a_closing_order(desk: Desk, when: str):
    """If it arrived it is kept, and if it did not another one replaces it."""
    opened(desk)
    desk.market.next_day()
    desk.market.crash = when
    with pytest.raises(Crash):
        desk.run(LAST + '09:41')

    for minute in range(42, 50):
        desk.run(f'{LAST}09:{minute}')

    assert desk.market.refs == [CLOSE if when == 'after' else AGAIN]
    assert desk.run(LAST + '09:50') == []


def test_a_rejected_closing_order_is_tried_again_every_minute(desk: Desk):
    """Each attempt is an order of its own, once the last one is over."""
    opened(desk)
    desk.market.next_day()
    problem = OrderEvent(datetime.now(UTC), 17, 1, error=Problem(201, 'x'))
    for ref in (CLOSE, AGAIN):
        desk.market.responses[ref] = SimulatedReply((problem,))

    alarms = desk.run(LAST + '09:41')
    assert f'{CLOSE}: the order is rejected (errors 201)' in alarms
    assert any('closing orders are working for 0' in text for text in alarms)
    desk.run(LAST + '09:42')
    desk.run(LAST + '09:43')

    assert desk.run(LAST + '09:45') == []
    assert desk.market.refs == ['pi-a1-c3']


@pytest.mark.parametrize(
    ('day', 'send', 'cutoff', 'last'),
    [
        ('2026-03-05', '09:41', '15:40', '15:58'),
        # The day after Thanksgiving closes at 13:00.
        ('2026-11-27', '09:41', '12:40', '12:58'),
    ],
)
def test_after_the_auctions_last_moment_the_market_takes_it(
    desk: Desk, day: str, send: str, cutoff: str, last: str
):
    """At the auction until 20 minutes before the close, then at once until two."""
    first = str(date.fromisoformat(day) - timedelta(days=2))
    pair = order_pair(first=first, last=day)
    if day.startswith('2026-11'):
        pair['close']['send_by'] = f'{day}T12:30:00-05:00'
    give(desk, reference_day='2026-03-02', **pair)
    desk.run(f'{first} 09:05')
    desk.market.fill(OPEN, at(f'{first} 09:30'))
    desk.run(f'{first} 09:45')
    desk.market.next_day()
    desk.market.port = 'refused the connection'
    for when in (send, cutoff):
        assert any('IB could not be asked' in a for a in desk.run(f'{day} {when}'))
    desk.market.port = ''

    alarms = desk.run(at(f'{day} {last}') - timedelta(seconds=1))

    assert desk.market.sent[-1].timing is Timing.DAY
    assert 'a1: closing at the market and not at the close' in alarms
    desk.market.fill(CLOSE, desk.now)
    assert desk.run(f'{day} {last}') == []
    assert desk.results['a1']['timing']['close_in_time'] is False


def test_a_position_left_over_night_is_closed_at_the_next_open(desk: Desk):
    """It raises an alarm until it is gone, also when nothing can be done."""
    opened(desk)
    desk.market.next_day()
    desk.market.port = 'refused the connection'
    desk.run(LAST + '15:50')
    desk.market.port = ''

    assert any('left after their session' in t for t in desk.run(LAST + '16:01'))
    assert desk.market.refs == []
    assert any('left after' in t for t in desk.run('2026-03-06 03:00'))
    desk.run('2026-03-06 09:30')
    assert desk.market.refs == []
    desk.run('2026-03-06 09:31')
    assert desk.market.sent[-1].timing is Timing.DAY
    desk.market.fill(CLOSE, desk.now)

    assert desk.run('2026-03-06 09:32') == []
    assert desk.kinds()[-2:] == [Kind.LATE, Kind.FINISHED]
    assert desk.results['a1']['timing']['late'] is True


def test_a_halted_stock_is_tried_again_every_session(desk: Desk):
    """The market order of a day ends with it, and the next day sends another."""
    closing(desk)
    desk.market.end(CLOSE)
    desk.run(LAST + '16:01')
    for number, day in enumerate(('2026-03-06', '2026-03-09', '2026-03-10'), 2):
        desk.market.next_day()
        assert desk.run(f'{day} 09:31')
        assert desk.market.refs == [f'pi-a1-c{number}']
        desk.market.end(f'pi-a1-c{number}')
        assert desk.run(f'{day} 16:01')

    assert len(desk.market.sent) == 5


def test_an_inactive_closing_order_is_replaced(desk: Desk):
    """IB lists it, and it cannot fill."""
    closing(desk)
    row = desk.market.row(CLOSE)
    desk.market.working = [
        WorkingOrder(replace(row.order, status='Inactive'), row.why_held)
    ]

    assert f'{CLOSE}: IB lists the order as inactive' in desk.run(LAST + '10:00')
    assert desk.run(LAST + '10:03') == []
    assert desk.market.refs == [AGAIN]


def test_no_more_is_closed_than_ib_shows(desk: Desk):
    """The smaller number counts, and the difference is an alarm."""
    opened(desk)
    desk.market.next_day()
    desk.market.holdings[CONTRACT] = 7

    alarms = desk.run(LAST + '09:41')

    assert 'a1: the ledger counts 10 shares, IB shows 7' in alarms
    assert desk.market.sent[-1].shares == 7


def test_no_more_is_closed_than_the_ledger_counts(desk: Desk):
    """The other shares are somebody else's."""
    opened(desk)
    desk.market.next_day()
    desk.market.holdings[CONTRACT] = 15

    alarms = desk.run(LAST + '09:41')

    assert 'a1: the ledger counts 10 shares, IB shows 15' in alarms
    assert desk.market.sent[-1].shares == 10
    desk.run(LAST + '09:42')
    assert len(desk.market.sent) == 2


def test_a_position_on_the_other_side_is_left_alone(desk: Desk):
    """Closing it would make it larger."""
    opened(desk)
    desk.market.next_day()
    desk.market.holdings[CONTRACT] = -10

    assert any('IB shows -10' in text for text in desk.run(LAST + '09:41'))
    assert len(desk.market.sent) == 1


def test_a_closing_order_for_shares_that_are_gone_is_taken_back(desk: Desk):
    """Somebody sold them; the order would open the other side. Two looks agree first."""
    closing(desk)
    desk.market.holdings[CONTRACT] = 0

    assert any('IB shows 0' in text for text in desk.run(LAST + '10:00'))
    desk.run(at(LAST + '10:00') + timedelta(seconds=59))
    assert desk.market.refs == [CLOSE]
    desk.run(LAST + '10:01')
    assert desk.market.refs == []
    desk.run(LAST + '10:08')
    assert Kind.FINISHED not in desk.kinds()
    desk.run(LAST + '10:15')

    assert desk.kinds()[-1] is Kind.FINISHED
    assert 'is gone at IB' in desk.results['a1']['finished']


def test_a_short_excess_cancels_nothing(desk: Desk):
    """The position is reported before the fill, and both agree a moment later."""
    closing(desk)
    desk.market.fill(CLOSE, at(LAST + '15:59'), 4, told=False)
    desk.market.working = [
        WorkingOrder(replace(row.order, filled_quantity=0), None)
        for row in desk.market.working
    ]
    desk.run(LAST + '15:59')
    row = desk.market.row(CLOSE)
    desk.market.working = [
        WorkingOrder(replace(row.order, filled_quantity=4), row.why_held)
    ]
    desk.run(at(LAST + '15:59') + timedelta(seconds=70))

    assert desk.market.cancelled == []


def test_a_cancelled_closing_order_waits_for_its_last_fills(desk: Desk):
    """Shares it filled may show in the position a little later."""
    closing(desk)
    desk.market.fill(CLOSE, at(LAST + '10:00'), 4, told=False, moved=False)
    row = desk.market.row(CLOSE)
    desk.market.working = [
        WorkingOrder(replace(row.order, filled_quantity=None), row.why_held)
    ]
    desk.market.end(CLOSE)

    def arrive() -> None:
        desk.market.holdings[CONTRACT] = 6

    desk.on_pause = arrive
    desk.run(LAST + '10:00')

    assert desk.market.sent[-1].shares == 6


def test_a_fill_of_yesterday_is_taken_from_the_position(desk: Desk):
    """IB's API returns only today's executions, and nobody was connected yesterday."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), told=False)
    desk.market.next_day()

    alarms = desk.run('2026-03-04 09:00')
    desk.run('2026-03-04 09:05')

    assert 'a1: the ledger counts 0 shares, IB shows 10' in alarms
    assert desk.run(LAST + '09:41') == []
    assert (desk.market.sent[-1].side, desk.market.sent[-1].shares) == (Side.BUY, 10)


def test_a_position_that_does_not_fit_the_opening_is_left_to_a_person(desk: Desk):
    """More shares than were ordered cannot all be its fill."""
    give(desk)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), told=False)
    desk.market.holdings[CONTRACT] = 15
    desk.market.next_day()
    desk.run('2026-03-04 09:00')
    desk.run('2026-03-04 09:05')

    assert any('IB shows 15' in text for text in desk.run(LAST + '09:41'))
    assert len(desk.market.sent) == 1


def test_a_position_is_not_taken_for_a_fill_too_early(desk: Desk):
    """Its execution may still come within ten minutes of the auction."""
    give(desk)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), told=False)
    desk.market.completed.clear()
    desk.run('2026-03-03 09:31')
    desk.run('2026-03-03 09:33')
    assert desk.orders()[0].ended is not None
    assert desk.orders()[0].filled == 0

    desk.run('2026-03-03 09:40')

    assert desk.orders()[0].filled == 10


def test_the_position_is_read_again_just_before_a_closing_order(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """Somebody may trade while the pass is on its way."""
    opened(desk)
    desk.market.next_day()
    resolve = desk.market.resolve

    def trade_meanwhile(*listing: str) -> Stock:
        desk.market.holdings[CONTRACT] = 6
        return resolve(*listing)

    monkeypatch.setattr(desk.market, 'resolve', trade_meanwhile)
    desk.run(LAST + '09:41')

    assert desk.market.sent[-1].shares == 6


def test_an_old_excess_does_not_count_for_a_new_one(desk: Desk):
    """Two looks have to agree in a row."""
    closing(desk)
    for when, held in (('10:00', 0), ('10:02', 10), ('12:00', 0)):
        desk.market.holdings[CONTRACT] = held
        desk.run(LAST + when)

    assert desk.market.refs == [CLOSE]


def test_a_stock_under_another_contract_is_not_closed_blindly(desk: Desk):
    """After a merger, say, the symbol can belong to another company."""
    opened(desk)
    desk.market.next_day()
    desk.market.stocks = [replace(STOCKS[0], contract_id=555)]

    assert any('another contract' in text for text in desk.run(LAST + '09:41'))
    assert len(desk.market.sent) == 1


def test_an_execution_of_another_stock_or_side_is_not_counted(desk: Desk):
    """The reference alone does not make it ours."""
    give(desk)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))
    (fill,) = desk.market.fills
    wrong = replace(fill.execution, execution_id='0000.0009.01', side=Side.SELL)
    desk.market.fills.append(replace(fill, execution=wrong))

    alarms = desk.run('2026-03-03 09:45')

    assert alarms == [f'{OPEN}: IB reports an execution of another stock or side']
    assert desk.orders()[0].filled == 10


def test_two_orders_with_one_reference_are_an_alarm(desk: Desk):
    """The program sends each reference once."""
    give(desk)
    desk.run(DUE)
    row = desk.market.row(OPEN)
    desk.market.working.append(
        WorkingOrder(replace(row.order, order_id=77), row.why_held)
    )

    assert f'{OPEN}: IB lists 2 orders with this reference' in desk.run(
        '2026-03-03 09:10'
    )


def test_a_position_that_comes_back_is_an_alarm(desk: Desk):
    """The instruction was finished, so no closing order will come."""
    closing(desk)
    desk.market.fill(CLOSE, at(LAST + '16:00'))
    assert desk.run(LAST + '16:01') == []
    give(
        desk,
        'b1',
        symbol=symbol(0),
        **order_pair(first='2026-03-06', last='2026-03-09'),
    )
    desk.market.holdings[CONTRACT] = 3

    alarms = desk.run('2026-03-06 09:05')

    assert alarms == ['a1: it is finished, and IB shows a position again']


def test_an_unreadable_foreign_order_stops_openings_and_no_closing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """An order placed by hand for half a share makes the whole list unreadable."""
    opened(desk)
    desk.market.next_day()
    give(
        desk,
        'b1',
        symbol=symbol(0),
        **order_pair(opening='close', first='2026-03-05', last='2026-03-06'),
    )
    whole = desk.market.open_orders
    strict = [True]

    def unreadable() -> list[WorkingOrder]:
        if strict:
            strict.pop()
            message = 'not a whole number of shares'
            raise BrokerError(message)
        return whole()

    with monkeypatch.context() as patch:
        patch.setattr(desk.market, 'open_orders', unreadable)
        alarms = desk.run(LAST + '09:46')
    assert desk.market.refs == [CLOSE]
    assert any('cannot be read whole' in text for text in alarms)

    assert desk.run(LAST + '09:47') == []
    assert desk.market.refs == [CLOSE, 'pi-b1-o']


@pytest.mark.parametrize('read', ['executions', 'completed_orders'])
def test_records_that_cannot_be_read_hold_no_closing_order_back(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, read: str
):
    """And nothing is taken for missing while they cannot."""
    give(desk)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))
    if read == 'completed_orders':
        desk.run('2026-03-03 09:45')

    def fail(**_: object) -> None:
        message = 'not a whole number of shares'
        raise BrokerError(message)

    monkeypatch.setattr(desk.market, read, fail)
    desk.run('2026-03-03 09:46')
    alarms = desk.run(LAST + '09:41')
    assert any('cannot be read: not a whole' in text for text in alarms)
    assert desk.market.refs == [CLOSE]
    desk.market.lose(CLOSE)
    for minute in (42, 44, 46):
        desk.run(f'{LAST}09:{minute}')

    assert len(desk.market.sent) == 2


# Stopping


def test_halt_opens_nothing_and_keeps_closing_orders(desk: Desk):
    """An opening order that has not filled is taken back."""
    closing(desk)
    give(
        desk,
        'b1',
        symbol=symbol(0),
        **order_pair(opening='close', first='2026-03-05', last='2026-03-06'),
    )
    give(
        desk,
        'c1',
        symbol=symbol(1),
        **order_pair(opening='close', first='2026-03-06', last='2026-03-09'),
    )
    desk.run(LAST + '09:50')
    assert desk.market.refs == [CLOSE, 'pi-b1-o']

    assert desk.switch(Switch.HALT, LAST + '10:00') == []

    assert desk.market.refs == [CLOSE]
    assert desk.kinds('b1')[-1] is Kind.FINISHED
    desk.market.fill(CLOSE, at(LAST + '16:00'))
    desk.run(LAST + '16:01')
    assert desk.kinds()[-1] is Kind.FINISHED
    desk.run('2026-03-06 09:50')
    assert desk.kinds('c1') == []
    assert desk.beat['switch'] == 'halt'
    desk.switch(Switch.OFF, '2026-03-06 09:51')
    assert desk.kinds('c1') == [Kind.CLAIMED]


def test_halt_still_sends_closing_orders(desk: Desk):
    """No stop holds them back."""
    opened(desk)
    desk.market.next_day()
    desk.switch(Switch.HALT, '2026-03-04 12:00')

    assert desk.run(LAST + '09:41') == []
    assert desk.market.refs == [CLOSE]


@pytest.mark.parametrize('stage', ['before', 'working'])
def test_flatten_closes_everything_at_the_market(desk: Desk, stage: str):
    """Orders for an auction are taken back first, and only then the market is used."""
    if stage == 'working':
        closing(desk)
        when = LAST + '11:00'
    else:
        opened(desk)
        when = '2026-03-04 11:00'
        desk.market.next_day()

    def fill() -> None:
        for ref in desk.market.refs:
            if desk.market.sent[-1].timing is Timing.DAY:
                desk.market.fill(ref, desk.now)

    desk.on_pause = fill

    assert desk.switch(Switch.FLATTEN, when) == []

    assert desk.market.holdings[CONTRACT] == 0
    assert desk.market.sent[-1].timing is Timing.DAY
    assert desk.kinds()[-1] is Kind.FINISHED


def test_flatten_outside_the_session_waits_and_says_so(desk: Desk):
    """The next session's first pass closes the position."""
    opened(desk)
    desk.market.next_day()

    alarms = desk.switch(Switch.FLATTEN, '2026-03-03 20:00')
    assert alarms == ['a1: 10 shares are still to be closed']
    assert len(desk.market.sent) == 1
    desk.run('2026-03-04 09:31')

    assert desk.market.sent[-1].timing is Timing.DAY


# The clock, the ledger and strangers


def test_a_clock_behind_stops_openings_and_no_closing(desk: Desk):
    """What is open is closed by the clock as it is."""
    opened(desk)
    desk.market.next_day()
    desk.run('2026-03-06 08:00')
    give(
        desk,
        'b1',
        symbol=symbol(0),
        **order_pair(first='2026-03-05', last='2026-03-06'),
    )

    alarms = desk.run(LAST + '09:05')
    assert any('the clock says' in text for text in alarms)
    desk.run(LAST + '09:41')
    assert desk.market.refs == [CLOSE]
    desk.market.fill(CLOSE, at(LAST + '16:00'))
    desk.run(LAST + '16:01')

    assert desk.kinds()[-1] is Kind.FINISHED
    assert desk.beat['clock'] == 'behind'


def test_a_person_can_start_a_new_count_of_the_clock(desk: Desk):
    """After a clock that ran ahead; the claims stay, and openings go on."""
    desk.run('2026-04-03 09:00')
    give(desk)
    desk.run('2026-03-03 09:04')
    assert desk.beat['clock'] == 'behind'

    status, line = desk.reset_clock()

    assert status == 0
    assert '2026-04-03 09:00:00 EDT was given up' in line
    assert desk.run(DUE) == []
    assert desk.market.refs == [OPEN]
    status, line = desk.reset_clock()
    assert status == 1
    assert 'the clock is not behind' in line


def test_sending_needs_a_ledger_a_person_asked_for(tmp_path: Path):
    """A ledger that is lost would let every order be sent again."""
    desk = Desk(tmp_path)
    give(desk)

    alarms = desk.run(DUE)
    assert any('--first-run' in text for text in alarms)
    assert not desk.config.ledger.exists()
    desk.begin()
    status, _ = make_pass(desk.config, desk.tools, first_run=True)
    assert status == 1
    assert any('there is one' in text for text in desk.beat['alarm'])


def test_an_order_of_ours_the_ledger_does_not_know_stops_openings(desk: Desk):
    """The ledger may be an old copy."""
    desk.market.working.append(
        WorkingOrder(
            BrokerOrder(
                'pi-zz-o', 5, 3, 17, 999, Side.BUY, 1, 'MKT', 'OPG', 'Submitted', 0
            ),
            '',
        )
    )
    give(desk)

    assert any('the ledger does not' in text for text in desk.run(DUE))
    assert desk.kinds() == []


def test_a_closed_port_is_an_alarm_only_when_it_is_needed(desk: Desk):
    """The heartbeat says what the port did."""
    desk.market.port = 'refused the connection'
    assert desk.run('2026-03-03 08:00') == []
    give(desk)

    alarms = desk.run(DUE)

    assert any('refused the connection' in text for text in alarms)
    assert desk.kinds() == []
    assert desk.beat['gateway'] == 'the port refused the connection'
    desk.market.port = ''
    assert desk.run('2026-03-03 09:10') == []
    assert any('refused' in row['text'] for row in desk.beat['recent_alarms'])


def test_an_account_that_changes_ends_the_pass_with_an_alarm(desk: Desk):
    """The broker's own check refuses the session."""
    desk.market.account_matches = False
    give(desk)

    assert any('account check failed' in text for text in desk.run(DUE))
    assert desk.market.sent == []


def test_another_process_with_the_lock_is_told_apart(desk: Desk):
    """The pass under way writes the heartbeat."""
    before = desk.config.heartbeat.read_bytes()
    with RunLock.acquire(lock_path(desk.config.locks, ACCOUNT)):
        status, _ = make_pass(desk.config, desk.tools)

    assert status == 3
    assert desk.config.heartbeat.read_bytes() == before


def test_an_unexpected_failure_still_leaves_a_heartbeat(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """It names the kind of failure and no more."""
    give(desk)

    def fail() -> None:
        raise KeyError(ACCOUNT)

    monkeypatch.setattr(desk.market, 'positions', fail)

    assert desk.run(DUE) == ['the pass stopped: KeyError']


# What is recorded


def test_the_results_hold_prices_costs_and_times(desk: Desk):
    """Slippage is in basis points against us, and the borrow fee an estimate."""
    give(desk, **order_pair('sell', 'close', 'close', '2026-03-03', '2026-03-04'))
    desk.lend('2026-03-03 09:40')
    desk.run('2026-03-03 09:46')
    desk.market.fill(OPEN, at('2026-03-03 16:00'), price='49.95')
    desk.market.bars[STOCKS[0], 'TRADES'] = [
        DailyBar(date(2026, 3, day), Decimal(49), None, None, Decimal(price), None)
        for day, price in ((3, '50.00'), (4, '51.00'))
    ]
    desk.run('2026-03-03 16:12')
    desk.market.next_day()
    desk.run('2026-03-04 09:41')
    desk.market.fill(CLOSE, at('2026-03-04 16:00'), price='51.051')
    desk.run('2026-03-04 16:12')

    result = desk.results['a1']
    first, last = (order['fills'][0] for order in result['orders'])
    assert first['slippage_bps']['close'] == '10.00'
    assert last['slippage_bps']['close'] == '10.00'
    assert (first['commission'], first['currency']) == ('1.00', 'USD')
    # 499.50 at 3.6% for the one day between the two settlements.
    assert result['borrow_fee_estimate'] == '0.05'
    assert result['timing'] == {
        'not_before': '2026-03-03T09:45:00-05:00',
        'waited_seconds': 60.0,
        'open_in_time': True,
        'close_in_time': True,
        'late': False,
    }
    assert result['live_possible'] is True


def test_a_corrected_execution_counts_once(desk: Desk):
    """IB sends it again under a later revision."""
    give(desk)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))
    (fill,) = desk.market.fills
    better = replace(fill.execution, execution_id='0000.0001.02', price=Decimal(49))
    desk.market.fills.append(replace(fill, execution=better))

    assert desk.run('2026-03-03 09:45') == []
    assert [fill.price for fill in desk.orders()[0].fills] == [Decimal(49)]


def test_a_commission_can_come_later(desk: Desk):
    """The execution is recorded without it first."""
    give(desk, **order_pair(last='2026-03-03'))
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))
    whole = desk.market.fills[0]
    desk.market.fills[0] = replace(whole, commission_and_fees=None)
    desk.run('2026-03-03 09:31')
    assert desk.results['a1']['orders'][0]['fills'][0]['commission'] is None
    desk.market.fills[0] = whole
    desk.run('2026-03-03 09:41')

    assert desk.results['a1']['orders'][0]['fills'][0]['commission'] == '1.00'


def test_late_orders_are_looked_after_until_the_gateway_restarts(desk: Desk):
    """After that the day's executions can no longer be asked for."""
    closing(desk)
    desk.market.port = 'refused the connection'
    close = at(LAST + '16:00')

    desk.run(close + EVENING)
    assert desk.beat['gateway'] != 'not needed'
    desk.run(close + EVENING + timedelta(minutes=1))
    assert desk.beat['gateway'] == 'not needed'


def test_a_changed_file_is_an_alarm_and_not_acted_on(desk: Desk):
    """As in a dry run."""
    path = give(desk)
    desk.run('2026-03-03 08:00')
    path.write_bytes(raw(shares=11))

    assert desk.run(DUE) == ['changed: a1: the recorded instruction stands']
    assert desk.market.sent == []
    assert json.loads(desk.config.heartbeat.read_text())['status'] == 1


def test_an_execution_that_contradicts_another_stops_nothing_else(desk: Desk):
    """It is left out with an alarm, and every closing order still goes out."""
    opened(desk)
    (fill,) = desk.market.fills
    wrong = replace(fill.execution, execution_id='0000.0001.02', quantity=9)
    desk.market.fills.append(replace(fill, execution=wrong))
    desk.market.next_day()
    desk.market.fills.append(replace(fill, execution=wrong))

    alarms = desk.run(LAST + '09:41')

    assert any('differ in order, contract or shares' in text for text in alarms)
    assert desk.market.refs == [CLOSE]
    assert desk.market.sent[-1].shares == 10


def test_a_folder_that_cannot_be_read_holds_no_closing_order_back(desk: Desk):
    """Only the openings need it."""
    opened(desk)
    desk.market.next_day()
    inbox = desk.config.instructions
    inbox.chmod(0)
    try:
        alarms = desk.run(LAST + '09:41')
    finally:
        inbox.chmod(0o700)

    assert alarms == ['the folder cannot be read: PermissionError']
    assert desk.market.refs == [CLOSE]
