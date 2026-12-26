"""Carry out paper instructions against the simulated IB, pass by pass."""

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.broker.port import (
    AccountMismatchError,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
)
from quant_trading.instruction_broker.port import (
    Availability,
    DailyBar,
    Execution,
    OrderEvent,
    Problem,
    Timing,
    WorkingOrder,
)
from quant_trading.instructions.command import make_pass
from quant_trading.instructions.run import EVENING
from quant_trading.instructions.store import InstructionLedger, Kind, Step, Switch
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
    from collections.abc import Collection
    from pathlib import Path

    from quant_trading.instruction_broker.port import Reply, Request, Stock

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
    assert desk.market.sessions == before
    before = desk.market.sessions
    assert desk.run('2026-03-07 12:00') != []
    assert desk.market.sessions == before
    assert desk.beat['gateway'] == 'not needed'


# Opening


def test_an_opening_without_a_trace_waits_for_a_person(desk: Desk):
    """No answer and no trace at IB proves nothing, so it is never sent again."""
    desk.market.responses[OPEN] = SimulatedReply()
    give(desk)
    missing = f'{OPEN}: IB shows it nowhere; 10 shares may still trade'

    assert any('unknown' in text for text in desk.run(DUE))
    for when in ('09:06', '09:41', '16:30'):
        assert desk.run(f'2026-03-03 {when}') == [missing]
    # The alarm stays when nothing is asked of IB, and on later days.
    assert desk.run('2026-03-03 23:00') == [missing]
    assert desk.run('2026-03-04 12:00') == [missing]
    assert len(desk.market.sent) == 1
    assert desk.results['a1']['timing']['open_in_time'] is None

    assert desk.tell('settle', OPEN, filled=0)[0] == 0

    assert desk.run('2026-03-04 12:01') == []
    assert desk.kinds()[-1] is Kind.FINISHED
    assert desk.results['a1']['finished'] == 'nothing was opened'


def test_an_opening_whose_answer_was_lost_is_found_again(desk: Desk):
    """It had arrived; the next connection lists it, and it is closed like any other."""
    desk.market.responses[OPEN] = SimulatedReply(
        transport_error='ConnectionError', arrived=True
    )
    give(desk)
    assert desk.run(DUE) == [f'{OPEN}: the order is unknown (ConnectionError)']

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
    problem = OrderEvent(datetime.now(UTC), 41, 1, error=Problem(201, f'no {ACCOUNT}'))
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
        give(desk, max_notional='7300', shares=21)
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
        ({'when': '2026-03-03 09:08'}, 'the borrow list is from the future'),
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
    event = OrderEvent(datetime.now(UTC), 41, 1, 'PreSubmitted', 'locate')
    desk.market.responses[OPEN] = SimulatedReply((event,))
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.run(DUE)
    desk.run('2026-03-03 09:19')
    assert desk.market.refs == [OPEN]

    assert desk.run('2026-03-03 09:20') == []

    assert desk.market.refs == []
    (order,) = desk.orders()
    assert [step.kind for step in order.steps] == [
        Step.TRIED,
        Step.ANSWERED,
        Step.HELD,
        Step.CANCEL,
        Step.ENDED,
    ]
    assert desk.kinds()[-1] is Kind.FINISHED
    row = desk.results['a1']['orders'][0]
    assert (row['held'], row['held_seconds']) == (True, 930.0)


def test_a_hold_that_comes_late_is_heard_in_the_same_pass(desk: Desk):
    """The first answer may only say that the order arrived."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.market.late = [
        OrderEvent(datetime.now(UTC), 41, 1, error=Problem(404, 'x')),
        OrderEvent(datetime.now(UTC), 41, 1, 'PreSubmitted', 'locate'),
    ]

    desk.run(DUE)

    assert desk.orders()[0].steps[-1].kind is Step.HELD


def test_a_refused_cancel_is_raised_and_tried_again(desk: Desk):
    """The order may still fill, so somebody has to know."""
    refusal = OrderEvent(datetime.now(UTC), 41, 1, error=Problem(10148, 'x'))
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


def test_a_closing_order_that_is_shown_nowhere_is_not_replaced(desk: Desk):
    """It can still trade, and with a second one the position would turn around."""
    closing(desk)
    desk.market.lose(CLOSE)

    for when in ('10:00', '10:01', '10:30', '15:41', '15:57'):
        alarms = desk.run(LAST + when)
        assert f'{CLOSE}: IB shows it nowhere; 10 shares may still trade' in alarms
        assert any('IB lists closing orders for 0' in text for text in alarms)

    assert desk.market.refs == [CLOSE]
    desk.market.hidden.clear()
    assert desk.run(LAST + '15:58') == []
    desk.market.fill(CLOSE, at(LAST + '16:00'))
    assert desk.run(LAST + '16:01') == []
    assert desk.market.holdings[CONTRACT] == 0


def test_a_person_can_say_what_became_of_a_closing_order(desk: Desk):
    """Then, and only then, another one goes out for the rest."""
    closing(desk)
    desk.market.lose(CLOSE)
    desk.run(LAST + '10:00')
    desk.market.working.clear()
    desk.market.holdings[CONTRACT] = 6

    status, line = desk.tell('settle', CLOSE, filled=11)
    assert (status, 'at most 10 shares' in line) == (1, True)
    assert desk.tell('settle', CLOSE, filled=4)[0] == 0
    assert desk.run(LAST + '10:05') == []

    assert desk.market.refs == [AGAIN]
    assert desk.market.sent[-1].shares == 6
    status, line = desk.tell('settle', CLOSE, filled=4)
    assert (status, 'settled already' in line) == (1, True)


@pytest.mark.parametrize('when', ['before', 'after'])
def test_a_process_that_ends_around_a_closing_order(desk: Desk, when: str):
    """If it arrived it is found, and if not nobody can tell: a person has to."""
    opened(desk)
    desk.market.next_day()
    desk.market.crash = when
    with pytest.raises(Crash):
        desk.run(LAST + '09:41')

    alarms = [desk.run(f'{LAST}09:{minute}') for minute in range(42, 50)][-1]

    if when == 'after':
        assert (desk.market.refs, alarms) == ([CLOSE], [])
    else:
        assert desk.market.refs == []
        assert any(f'{CLOSE}: IB shows it nowhere' in text for text in alarms)


def test_a_rejected_closing_order_is_tried_again_every_minute(desk: Desk):
    """Each attempt is an order of its own, once the last one is over."""
    opened(desk)
    desk.market.next_day()
    problem = OrderEvent(datetime.now(UTC), 41, 1, error=Problem(201, 'x'))
    for ref in (CLOSE, AGAIN):
        desk.market.responses[ref] = SimulatedReply((problem,))

    alarms = desk.run(LAST + '09:41')
    assert f'{CLOSE}: the order is rejected (errors 201)' in alarms
    assert any('IB lists closing orders for 0' in text for text in alarms)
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
    assert desk.results['a1']['timing']['close_in_auction_time'] is False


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
    assert Kind.LATE in desk.kinds()
    assert desk.kinds()[-1] is Kind.FINISHED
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


def restate(desk: Desk, ref: str, **changes: Any) -> None:
    """Have IB list one of our orders otherwise."""
    row = desk.market.row(ref)
    desk.market.working.remove(row)
    desk.market.working.append(replace(row, order=replace(row.order, **changes)))


def test_an_inactive_closing_order_is_replaced_once_it_is_over(desk: Desk):
    """IB lists it, and it cannot fill, so it is cancelled first."""
    closing(desk)
    restate(desk, CLOSE, status='Inactive')

    assert desk.run(LAST + '10:00') == []

    assert [row.order.order_ref for row in desk.market.cancelled] == [CLOSE]
    assert desk.market.refs == [AGAIN]


@pytest.mark.parametrize(
    'change',
    [
        {'status': 'PendingCancel'},
        {'status': 'PendingSubmit'},
        {'quantity': 1},
        {'side': Side.BUY},
        {'client_id': 7},
        {'contract_id': 901},
    ],
    ids=str,
)
def test_only_an_order_listed_as_it_was_sent_protects(
    desk: Desk, change: dict[str, Any]
):
    """Anything else is an alarm, and still counts as able to trade."""
    closing(desk)
    restate(desk, CLOSE, **change)

    alarms = desk.run(LAST + '15:41')

    assert 'a1: 10 shares are open, and IB lists closing orders for 0' in alarms[-1]
    assert any('10 shares may still trade' in text for text in alarms)
    assert len(desk.market.sent) == 2


def test_a_held_closing_order_is_an_alarm_and_ends_with_the_auction(desk: Desk):
    """After its last moment it is taken back, and the market gets the rest."""
    closing(desk)
    desk.market.hold(CLOSE, 'hold')

    assert f'{CLOSE}: IB holds it back' in desk.run(LAST + '10:00')
    assert desk.market.refs == [CLOSE]
    desk.run(LAST + '15:40')

    assert desk.market.refs == [AGAIN]
    assert desk.market.sent[-1].timing is Timing.DAY


def test_an_answer_alone_is_no_protection(desk: Desk, monkeypatch: pytest.MonkeyPatch):
    """IB took the order, and its list does not show it."""
    opened(desk)
    desk.market.next_day()
    place = desk.market.place

    def vanish(request: Request, **more: Any) -> Reply:
        reply = place(request, **more)
        desk.market.lose(request.order_ref)
        return reply

    monkeypatch.setattr(desk.market, 'place', vanish)

    alarms = desk.run(LAST + '09:41')

    assert f'{CLOSE}: IB shows it nowhere; 10 shares may still trade' in alarms
    assert any('IB lists closing orders for 0' in text for text in alarms)


def test_no_more_is_closed_than_ib_shows(desk: Desk):
    """The smaller number counts, and the difference is an alarm."""
    opened(desk)
    desk.market.next_day()
    desk.market.holdings[CONTRACT] = 7

    alarms = desk.run(LAST + '09:41')

    assert 'a1: the fills leave 10 shares, IB shows 7' in alarms
    assert desk.market.sent[-1].shares == 7


def test_shares_of_somebody_else_stop_new_orders_for_the_stock(desk: Desk):
    """Which of them are ours cannot be seen, so a person has to look."""
    opened(desk)
    desk.market.next_day()
    desk.market.holdings[CONTRACT] = 15

    alarms = desk.run(LAST + '09:41')

    assert 'a1: the fills leave 10 shares, IB shows 15' in alarms
    assert any('more shares than the recorded fills explain' in t for t in alarms)
    assert len(desk.market.sent) == 1
    desk.market.holdings[CONTRACT] = 10
    assert desk.run(LAST + '09:42') == []
    assert desk.market.refs == [CLOSE]


def foreign(contract: int = CONTRACT, side: Side = Side.SELL) -> WorkingOrder:
    """Return an order somebody placed by hand."""
    row = BrokerOrder(
        'by hand', 5, 0, 0, contract, side, 10, 'MOC', 'DAY', 'Submitted', 0
    )
    return WorkingOrder(row, None)


def test_an_order_of_somebody_else_stops_new_orders_for_the_stock(desk: Desk):
    """It could close the position too, and is nobody's here to cancel."""
    opened(desk)
    desk.market.next_day()
    desk.market.working.append(foreign())

    alarms = desk.run(LAST + '09:41')

    assert any('somebody else has an open order' in text for text in alarms)
    assert len(desk.market.sent) == 1
    assert desk.market.cancelled == []
    desk.market.working.clear()
    assert desk.run(LAST + '09:42') == []
    assert desk.market.refs == [CLOSE]


def test_an_order_in_another_stock_stops_nothing(desk: Desk):
    """Neither does one that cannot be read."""
    opened(desk)
    desk.market.next_day()
    desk.market.working.append(foreign(901))

    assert desk.run(LAST + '09:41') == []


@pytest.mark.parametrize('twice', [False, True])
def test_a_position_that_turned_around_stays_an_alarm(desk: Desk, *, twice: bool):
    """Also when the ledger and IB agree on it, in this pass and in later ones."""
    closing(desk)
    desk.market.lose(CLOSE)
    desk.run(LAST + '10:00')
    desk.tell('settle', CLOSE, filled=0)
    desk.run(LAST + '10:05')
    desk.market.fill(AGAIN, at(LAST + '16:00'))
    if twice:
        desk.market.hidden.clear()
        desk.market.fill(CLOSE, at(LAST + '16:00'))

    for when in ('16:01', '16:11', '20:00', '23:30'):
        alarms = desk.run(LAST + when)
        assert bool(alarms) is twice
        assert any('turned around' in text for text in alarms) is twice
    assert len(desk.market.sent) == 3
    if twice:
        # A person trades the shares away and says so.
        desk.market.holdings[CONTRACT] = 0
        assert desk.run('2026-03-06 10:00') != []
        assert desk.tell('finish', 'a1')[0] == 0
        assert desk.run('2026-03-06 10:01') == []
        assert desk.results['a1']['finished'] == 'by a person: a test'


def test_an_order_that_comes_back_is_counted_again(desk: Desk):
    """A person said it was over, and IB lists it beside its replacement."""
    closing(desk)
    desk.market.lose(CLOSE)
    desk.run(LAST + '10:00')
    desk.tell('settle', CLOSE, filled=0)
    desk.run(LAST + '10:05')
    assert desk.market.refs == [CLOSE, AGAIN]
    desk.market.hidden.clear()

    desk.run(LAST + '10:10')

    assert desk.market.refs == [CLOSE]
    assert len(desk.market.sent) == 3
    assert desk.run(LAST + '10:20') == []


def test_closing_orders_shrink_with_the_position_at_once(desk: Desk):
    """Close to the auction there is no time for a second look."""
    closing(desk)
    desk.market.holdings[CONTRACT] = 3

    alarms = desk.run(LAST + '15:39')

    assert 'a1: the fills leave 10 shares, IB shows 3' in alarms
    assert [r.order.order_ref for r in desk.market.cancelled] == [CLOSE]
    assert desk.market.refs == [AGAIN]
    assert desk.market.sent[-1].shares == 3


def test_a_position_that_is_gone_is_not_closed_and_not_forgotten(desk: Desk):
    """However often it is zero, only fills or a person end the instruction."""
    closing(desk)
    desk.market.holdings[CONTRACT] = 0

    for when in ('10:00', '10:11', '12:00'):
        assert 'a1: the fills leave 10 shares, IB shows 0' in desk.run(LAST + when)
    assert desk.market.refs == []
    assert Kind.FINISHED not in desk.kinds()
    desk.market.holdings[CONTRACT] = 10
    assert desk.run(LAST + '12:05') == []

    assert desk.market.refs == [AGAIN]


def test_a_fill_that_shows_after_the_cancel_is_looked_after(desk: Desk):
    """IB said the order was cancelled, and not how much it had filled."""
    give(desk)
    desk.run(DUE)
    unknown = f'{OPEN}: it is over, and IB has not said how many shares it filled'
    restate(desk, OPEN, filled_quantity=None)
    desk.market.end(OPEN)
    assert desk.run('2026-03-03 09:35') == [unknown]
    order = desk.market.completed[-1]
    desk.market.holdings[CONTRACT] = 3
    execution = BrokerExecution(
        '0000.0501.01', OPEN, 1, order.order_id, 41, CONTRACT, Side.BUY, 3, 3,
        Decimal(50), at(FILLED),
    )  # fmt: skip
    desk.market.fills.append(Execution(execution, Decimal(1), 'USD'))

    assert desk.run('2026-03-03 09:36') == [unknown]
    assert desk.run('2026-03-03 09:46') == []

    assert desk.orders()[0].final
    desk.market.next_day()
    assert desk.run(LAST + '09:41') == []
    assert desk.market.sent[-1].shares == 3


def test_agreement_counts_only_without_a_break(desk: Desk):
    """Ten minutes begin anew whenever the position differs from the fills."""
    give(desk)
    desk.run(DUE)
    restate(desk, OPEN, filled_quantity=None)
    desk.market.end(OPEN)
    for when, held in (('09:41', 0), ('09:46', 3), ('09:47', 0), ('09:55', 0)):
        desk.market.holdings[CONTRACT] = held
        assert desk.run(f'2026-03-03 {when}') != []
    assert not desk.orders()[0].final

    assert desk.run('2026-03-03 09:57') == []
    assert desk.kinds()[-1] is Kind.FINISHED


def test_a_fill_after_the_end_opens_the_instruction_again(desk: Desk):
    """IB said that nothing had filled, and was wrong. No other order is needed to see it."""
    give(desk)
    desk.run(DUE)
    desk.market.end(OPEN)
    assert desk.run('2026-03-03 09:35') == []
    assert desk.kinds()[-1] is Kind.FINISHED
    order = desk.market.completed[-1]
    desk.market.working.append(WorkingOrder(order, None))
    desk.market.fill(OPEN, at(FILLED), 3)
    desk.market.working.clear()

    assert desk.run('2026-03-03 09:41') == [
        'a1: it was finished, and an execution came to light'
    ]

    assert desk.run('2026-03-03 16:11') == []
    desk.market.next_day()
    assert desk.run(LAST + '09:41') == []
    assert desk.market.sent[-1].shares == 3


@pytest.mark.parametrize('day', ['2026-03-03', '2026-03-04'])
def test_a_position_alone_is_never_taken_for_a_fill(desk: Desk, day: str):
    """IB counts no fill, and one share of somebody else would fit the order."""
    give(desk)
    desk.run(DUE)
    desk.market.end(OPEN)
    desk.market.holdings[CONTRACT] = 1

    for when in ('09:45', '09:46', '10:30', '16:11'):
        alarms = desk.run(f'{day} {when}')
        assert alarms == ['a1: the fills leave 0 shares, IB shows 1']
    desk.run(LAST + '09:41')

    assert desk.orders()[0].filled == 0
    assert len(desk.market.sent) == 1


def test_a_fill_nobody_saw_waits_for_a_person(desk: Desk):
    """IB's API returns only today's executions, and nobody was connected yesterday."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), told=False)
    desk.market.next_day()

    assert 'a1: the fills leave 0 shares, IB shows 10' in desk.run('2026-03-04 09:00')
    assert desk.tell('settle', OPEN, filled=10)[0] == 0
    assert desk.run('2026-03-04 09:05') == []
    assert desk.run(LAST + '09:41') == []

    assert (desk.market.sent[-1].side, desk.market.sent[-1].shares) == (Side.BUY, 10)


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


def test_a_stock_is_looked_at_again_just_before_it_is_opened(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """Somebody bought one share while the borrow data were read."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)

    def trade_meanwhile(*_: object, **__: object) -> Availability:
        desk.market.holdings[CONTRACT] = 1
        return Availability(None, None)

    monkeypatch.setattr(desk.market, 'availability', trade_meanwhile)
    desk.run(DUE)

    assert desk.market.sent == []
    assert desk.results['a1']['reason'].startswith('the account already holds')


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
    desk.market.working.append(replace(row, order=replace(row.order, order_id=77)))

    (alarm,) = desk.run('2026-03-03 09:10')

    assert alarm.startswith(f'{OPEN}: IB lists it otherwise than it was sent')


def test_a_position_that_comes_back_is_taken_up_again(desk: Desk):
    """The instruction was finished, and nothing is sent without a fill to explain it."""
    closing(desk)
    desk.market.fill(CLOSE, at(LAST + '16:00'))
    assert desk.run(LAST + '16:01') == []
    desk.market.holdings[CONTRACT] = 3

    assert 'a1: it was finished, and IB shows a position in its stock' in desk.run(
        LAST + '16:05'
    )
    assert desk.run('2026-03-06 09:31') == ['a1: the fills leave 0 shares, IB shows 3']
    assert len(desk.market.sent) == 2


def test_an_unreadable_order_stops_only_its_own_stock(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """An order placed by hand for half a share could be about this position."""
    opened(desk)
    desk.market.next_day()
    give(
        desk,
        'b1',
        symbol=symbol(0),
        **order_pair(opening='close', first='2026-03-05', last='2026-03-06'),
    )
    whole = desk.market.open_orders

    def unreadable(contracts: Collection[int] | None = None) -> list[WorkingOrder]:
        if contracts is None or CONTRACT in contracts:
            message = 'not a whole number of shares'
            raise BrokerError(message)
        return whole(contracts)

    with monkeypatch.context() as patch:
        patch.setattr(desk.market, 'open_orders', unreadable)
        alarms = desk.run(LAST + '09:46')
    assert desk.market.refs == ['pi-b1-o']
    assert any("the stock's open orders cannot be read" in text for text in alarms)

    assert desk.run(LAST + '09:47') == []
    assert desk.market.refs == ['pi-b1-o', CLOSE]


def test_a_closing_order_off_the_list_protects_nothing_whatever_cannot_be_read(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """It was listed before, and why it no longer is cannot be seen."""
    closing(desk)
    desk.market.lose(CLOSE)

    def fail() -> None:
        message = 'not a whole number of shares'
        raise BrokerError(message)

    monkeypatch.setattr(desk.market, 'completed_orders', fail)
    alarms = desk.run(LAST + '15:52')

    assert any('IB lists closing orders for 0' in text for text in alarms)


@pytest.mark.parametrize('read', ['executions', 'completed_orders'])
def test_records_that_cannot_be_read_hold_back_no_proven_position(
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


@pytest.mark.parametrize('why', ['missing', 'uncancelled'])
def test_nothing_is_closed_while_the_opening_is_an_open_question(desk: Desk, why: str):
    """Four shares are proven, and the rest of the order may still fill."""
    give(desk, **order_pair(last='2026-03-03'))
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), 4)
    if why == 'missing':
        desk.market.lose(OPEN)
    desk.market.cancel_responses[OPEN] = SimulatedReply()

    alarms = desk.run('2026-03-03 09:41')

    assert len(desk.market.sent) == 1
    assert any(f'not known what became of {OPEN}' in text for text in alarms)
    desk.market.working.clear()
    desk.tell('settle', OPEN, filled=4)
    desk.run('2026-03-03 09:45')
    assert desk.market.sent[-1].shares == 4


def test_an_order_that_comes_back_after_the_end_is_taken_up_again(desk: Desk):
    """IB said it was cancelled, and lists it an hour later."""
    give(desk)
    desk.run(DUE)
    row = desk.market.row(OPEN)
    desk.market.end(OPEN)
    desk.run('2026-03-03 09:10')
    assert desk.kinds()[-1] is Kind.FINISHED
    desk.market.completed.clear()
    desk.market.working.append(row)

    assert 'a1: it was finished, and IB lists an order of it' in desk.run(
        '2026-03-03 09:12'
    )
    assert desk.beat['unfinished'] == ['a1']


def test_an_order_is_looked_at_from_the_minute_it_was_sent(desk: Desk):
    """Also before the hour in which other business of the day begins."""
    pair = order_pair()
    pair['open']['not_before'] = '2026-03-03T08:01:00-05:00'
    give(desk, **pair)
    desk.run('2026-03-03 08:01')
    desk.market.lose(OPEN)

    assert desk.run('2026-03-03 08:03') != []


def test_a_clock_set_back_makes_no_agreement_old(desk: Desk):
    """Ten minutes have to go by; a jump to an earlier hour is not that."""
    give(desk)
    desk.run(DUE)
    restate(desk, OPEN, filled_quantity=None)
    desk.market.end(OPEN)
    desk.run('2026-03-03 10:30')
    desk.run('2026-03-03 10:00')
    assert not desk.orders()[0].final

    desk.run('2026-03-03 10:41')
    assert desk.orders()[0].final


def test_a_pass_that_breaks_off_resolves_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """Its second connection looked at the instruction and did not come to a result."""
    closing(desk)
    desk.market.holdings[CONTRACT] = 3
    desk.run(LAST + '15:59')
    assert 'a1: the fills leave 10 shares, IB shows 3' in desk.beat['alarm']

    def mismatch(*_: object, **__: object) -> None:
        message = 'IB reports a missing or live account type'
        raise AccountMismatchError(message)

    def turn() -> None:
        monkeypatch.setattr(desk.market, 'resolve', mismatch)

    desk.market.cancel_responses.clear()
    desk.market.working.append(replace(desk.market.cancelled[-1], why_held=None))
    desk.market.completed.clear()
    desk.on_pause = turn
    desk.run('2026-03-06 09:31')

    assert any('IB shows 3' in text for text in desk.beat['alarm'])
    assert any('not the configured one' in text for text in desk.beat['alarm'])


# An account or a session that cannot be trusted


@pytest.mark.parametrize('moment', ['look', 'send', 'cancel'])
def test_another_account_ends_the_pass_and_needs_a_person(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, moment: str
):
    """Nothing is written on a further connection, although that one looks right."""
    give(desk)
    if moment == 'cancel':
        desk.run('2026-03-03 09:04')
    before = desk.market.sessions
    name = {'look': 'completed_orders', 'send': 'place', 'cancel': 'cancel'}[moment]

    def mismatch(*_: object, **__: object) -> None:
        message = 'IB reports a missing or live account type'
        raise AccountMismatchError(message)

    with monkeypatch.context() as patch:
        patch.setattr(desk.market, name, mismatch)
        if moment == 'cancel':
            desk.switch(Switch.HALT, DUE)
        else:
            desk.run(DUE)

    assert desk.market.sessions == before + 1
    assert desk.market.cancelled == []
    assert len(desk.market.sent) == (moment == 'cancel')
    give(desk, 'b1', symbol=symbol(0))
    if moment == 'cancel':
        desk.switch(Switch.OFF, '2026-03-03 09:06')
    alarms = desk.run('2026-03-03 09:07')
    assert any('not the configured one' in text for text in alarms)
    assert 'pi-b1-o' not in desk.market.refs
    assert desk.beat['issues'][0]['for_person'] is True

    assert desk.tell('acknowledge')[0] == 0
    desk.run('2026-03-03 09:08')
    assert 'pi-b1-o' in desk.market.refs


def test_a_lost_connection_ends_the_pass_before_anything_is_sent(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """IB says that it lost its data; the next connection starts afresh."""
    give(desk)
    completed = desk.market.completed_orders

    def lose() -> list[BrokerOrder]:
        desk.market.system.append(Problem(1100, f'connectivity lost {ACCOUNT}'))
        return completed()

    with monkeypatch.context() as patch:
        patch.setattr(desk.market, 'completed_orders', lose)
        alarms = desk.run(DUE)
    assert alarms == ['the pass stopped: IB reported system message 1100']
    assert desk.market.sent == []

    assert desk.run('2026-03-03 09:06') == []
    assert desk.market.refs == [OPEN]


# The last look before an order leaves


@pytest.mark.parametrize('what', ['time', 'clock', 'switch', 'list', 'session'])
def test_an_opening_is_looked_at_once_more_when_it_leaves(desk: Desk, what: str):
    """After the account check. It is recorded as not sent, and not tried again."""
    give(desk, **order_pair('sell'))
    desk.lend('2026-03-03 08:49' if what == 'list' else DUE)

    def change() -> None:
        if what == 'time':
            desk.now = at('2026-03-03 09:20:01')
        elif what == 'clock':
            desk.now -= timedelta(seconds=1)
        elif what == 'list':
            desk.now = at('2026-03-03 09:19:01')
        elif what == 'session':
            desk.market.system.append(Problem(1100, 'lost'))
        else:
            with desk.ledger() as ledger:
                ledger.set_switch(Switch.HALT, 'a test', desk.now)

    desk.market.before_guard = change
    alarms = desk.run('2026-03-03 09:19')
    desk.market.before_guard = lambda: None

    assert any(f'{OPEN}: it was not sent' in text for text in alarms)
    assert desk.market.sent == []
    (order,) = desk.orders()
    assert (order.state, order.final) == (Step.NOT_SENT, True)
    desk.now = at('2026-03-03 09:19:02')
    desk.run()
    desk.run('2026-03-03 09:30')
    assert desk.market.sent == []
    result = desk.results['a1']
    assert result['timing']['open_in_time'] is False
    assert result['live_possible'] is False
    assert result['orders'][0]['outcome'] == 'not sent'


def test_every_reading_of_the_clock_counts(desk: Desk, monkeypatch: pytest.MonkeyPatch):
    """The time had passed at one reading, so an earlier one opens nothing."""
    give(desk, **order_pair('sell'))
    desk.lend(DUE)

    def slow(*_: str) -> Stock:
        desk.now = at('2026-03-03 09:20:01')
        return STOCKS[0]

    def back(*_: object, **__: object) -> Availability:
        desk.now = at('2026-03-03 09:19:40')
        return Availability(None, None)

    monkeypatch.setattr(desk.market, 'resolve', slow)
    monkeypatch.setattr(desk.market, 'availability', back)
    desk.run('2026-03-03 09:19:39')

    assert desk.market.sent == []
    assert desk.beat['clock'] == 'behind'


def test_a_closing_order_that_misses_its_window_takes_the_next(desk: Desk):
    """The last moment for the auction passes during the account check."""
    opened(desk)
    desk.market.next_day()

    def late() -> None:
        desk.now = at(LAST + '15:40:01')
        desk.market.before_guard = lambda: None

    desk.market.before_guard = late
    alarms = desk.run(LAST + '15:39')

    assert any(f'{CLOSE}: it was not sent' in text for text in alarms)
    assert desk.market.refs == [AGAIN]
    assert desk.market.sent[-1].timing is Timing.DAY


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
    assert desk.kinds('c1')[0] is Kind.CLAIMED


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

    status, line = desk.tell('reset_clock')

    assert status == 0
    assert '2026-04-03 09:00:00 EDT was given up' in line
    assert desk.run(DUE) == []
    assert desk.market.refs == [OPEN]
    status, line = desk.tell('reset_clock')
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
                'pi-zz-o', 5, 3, 41, 999, Side.BUY, 1, 'MKT', 'OPG', 'Submitted', 0
            ),
            '',
        )
    )
    give(desk)

    assert any('is not in the ledger' in text for text in desk.run(DUE))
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

    assert any('not the configured one' in text for text in desk.run(DUE))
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
        'planned_at': '2026-03-03T09:45:00-05:00',
        'triggered_at': '2026-03-03T09:46:00-05:00',
        'claimed_at': '2026-03-03T09:46:00-05:00',
        'waited_seconds': 60.0,
        'gateway_waited_seconds': 0.0,
        'open_in_time': True,
        'close_as_planned': True,
        'close_in_auction_time': True,
        'late': False,
    }
    assert result['missing'] == []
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

    assert any('contradict each other' in text for text in alarms)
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


# What a person and a watcher can rely on


def test_no_output_names_the_account_whatever_brings_it(desk: Desk):
    """A strange reference, a file's name and content, an id, and a list."""
    row = foreign(999)
    desk.market.working.append(
        replace(row, order=replace(row.order, order_ref=f'pi-{ACCOUNT}'))
    )
    inbox = desk.config.instructions
    (inbox / f'{ACCOUNT}.json').write_text('{')
    (inbox / f'x-{ACCOUNT.lower()}.json').write_text('{')
    (inbox / 'b1.json').write_bytes(raw('b1', symbol=ACCOUNT))
    lower = ACCOUNT.lower()
    (inbox / f'{lower}-x.json').write_bytes(raw(f'{lower}-x'))
    give(desk, **order_pair('sell'))
    desk.lend(DUE)
    desk.write_list(
        desk.config.restricted_list,
        at(DUE).isoformat(),
        [{'symbol': 'FAKECO', 'triggered_at': ACCOUNT}],
    )

    alarms = desk.run(DUE)

    assert len(alarms) == 5
    texts = [
        desk.config.heartbeat.read_text(encoding='utf-8'),
        desk.config.results.read_text(encoding='utf-8'),
        *desk.lines,
    ]
    assert not [text for text in texts if ACCOUNT.casefold() in text.casefold()]


def test_an_alarm_stays_in_the_heartbeat_until_it_is_resolved(desk: Desk):
    """Somebody who looks once an hour sees it, with the time since when."""
    opened(desk)
    desk.market.next_day()
    desk.market.holdings[CONTRACT] = 7
    desk.run(LAST + '08:35')
    desk.run(LAST + '09:41')
    assert desk.beat['alarm'] != []
    since = desk.beat['issues'][0]['since']

    assert desk.run(LAST + '23:30') != []

    assert desk.beat['gateway'] == 'not needed'
    assert desk.beat['status'] == 1
    assert desk.beat['issues'][0]['since'] == since


def test_an_unconfirmed_cancel_is_no_success(desk: Desk):
    """Four connections, four cancels, and the order can still fill."""
    give(desk)
    desk.run(DUE)
    desk.market.cancel_responses[OPEN] = SimulatedReply()

    alarms = desk.switch(Switch.HALT, '2026-03-03 09:06')

    text = f'{OPEN}: its cancel is not confirmed; 10 shares can still trade'
    assert alarms == [text]
    assert len(desk.market.cancelled) == 4
    assert desk.run('2026-03-03 23:30') == [text]
    desk.market.cancel_responses.clear()
    assert desk.run('2026-03-03 23:33') == []


def test_halt_is_carried_out_at_any_time_of_day(desk: Desk):
    """An order sent before the hours in which open business is looked at."""
    pair = order_pair()
    pair['open']['not_before'] = '2026-03-03T08:01:00-05:00'
    give(desk, **pair)
    assert desk.run('2026-03-03 08:01') == []

    assert desk.switch(Switch.HALT, '2026-03-03 08:02') == []

    assert desk.market.refs == []
    assert len(desk.market.cancelled) == 1


def test_an_order_that_never_left_is_not_reported_as_in_time(desk: Desk):
    """The process ended before it was sent, and nobody knows that yet."""
    give(desk)
    desk.market.crash = 'before'
    with pytest.raises(Crash):
        desk.run(DUE)
    desk.run('2026-03-03 09:06')

    timing = desk.results['a1']['timing']
    assert timing['claimed_at'] == '2026-03-03T09:05:00-05:00'
    assert timing['open_in_time'] is False
    order = desk.results['a1']['orders'][0]
    assert (order['tried_at'], order['listed_at']) == (None, None)
    assert order['outcome'] == 'unresolved'


def test_the_plan_of_the_file_and_the_auction_are_told_apart(desk: Desk):
    """The order missed the file's time and made the auction's."""
    pair = order_pair(last='2026-03-03')
    pair['close']['send_by'] = '2026-03-03T09:35:00-05:00'
    give(desk, **pair)
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED))

    desk.run('2026-03-03 09:41')

    timing = desk.results['a1']['timing']
    assert timing['close_as_planned'] is False
    assert timing['close_in_auction_time'] is True


def test_the_wait_for_the_gateway_is_told_apart_from_the_whole_wait(desk: Desk):
    """The port was closed for four of the six minutes."""
    give(desk)
    desk.market.port = 'refused the connection'
    desk.run('2026-03-03 09:02')
    desk.market.port = ''
    desk.run('2026-03-03 09:06')

    timing = desk.results['a1']['timing']
    assert timing['waited_seconds'] == 360.0
    assert timing['gateway_waited_seconds'] == 240.0


def test_a_failure_to_write_is_kept_as_an_alarm(desk: Desk):
    """Also after the results can be written again."""
    desk.config.results.unlink()
    desk.config.results.mkdir()
    assert desk.run() == [
        'the results cannot be written: IsADirectoryError: Is a directory'
    ]
    desk.config.results.rmdir()

    assert desk.run() == []
    assert len(desk.beat['recent_alarms']) == 1


def test_an_alarm_that_cannot_be_kept_has_its_own_status(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """So has a heartbeat that cannot be written. The last line says which."""
    with monkeypatch.context() as patch:

        def full(*_: object, **__: object) -> None:
            message = 'disk full'
            raise sqlite3.OperationalError(message)

        patch.setattr(InstructionLedger, 'clear_issue', full)
        patch.setattr(InstructionLedger, 'raise_issue', full)
        desk.config.instructions.rmdir()
        status, line = make_pass(desk.config, desk.tools)
        assert (status, line) == (
            4,
            'stopped: the alarms cannot be kept: OperationalError',
        )
    desk.config.heartbeat.unlink()
    desk.config.heartbeat.mkdir()
    status, line = make_pass(desk.config, desk.tools)
    assert status == 4
    assert line.startswith('stopped: no heartbeat was written')


def test_the_first_run_and_resume_make_a_whole_pass(tmp_path: Path):
    """An instruction that is due goes out with either."""
    desk = Desk(tmp_path)
    give(desk)
    desk.now = at(DUE)
    make_pass(desk.config, desk.tools, first_run=True)
    assert desk.market.refs == [OPEN]
    desk.switch(Switch.HALT, '2026-03-03 09:06')
    give(desk, 'b1', symbol=symbol(0))

    desk.switch(Switch.OFF, '2026-03-03 09:10')

    assert desk.market.refs == ['pi-b1-o']


def test_missing_commissions_and_prices_are_asked_for_all_evening(desk: Desk):
    """Every ten minutes, one stock's failure not touching the others."""
    for name, stock in (('a1', 0), ('b1', 1)):
        give(desk, name, symbol=STOCKS[stock].symbol, **order_pair(last='2026-03-03'))
    desk.run(DUE)
    for name in ('a1', 'b1'):
        desk.market.fill(f'pi-{name}-o', at(FILLED))
    whole = list(desk.market.fills)
    desk.market.fills = [replace(f, commission_and_fees=None) for f in whole]
    desk.run('2026-03-03 09:41')
    for name in ('a1', 'b1'):
        desk.market.fill(f'pi-{name}-c1', at('2026-03-03 16:00'))
    # Only the second stock has its prices yet.
    bar = DailyBar(date(2026, 3, 3), Decimal(50), None, None, Decimal(50), None)
    desk.market.bars[STOCKS[1], 'TRADES'] = [bar]
    assert desk.run('2026-03-03 16:11') == []
    assert desk.results['a1']['missing'] == ['commissions', 'prices']
    assert desk.results['b1']['missing'] == ['commissions']
    desk.market.fills = whole + desk.market.fills[2:]
    desk.market.bars[STOCKS[0], 'TRADES'] = [bar]

    desk.run('2026-03-03 22:25')

    assert desk.results['a1']['missing'] == []
    assert desk.results['b1']['missing'] == []


def test_what_never_came_is_named_in_the_results(desk: Desk):
    """After the evening nobody asks for a commission any more."""
    give(desk, **order_pair(last='2026-03-03'))
    desk.run(DUE)
    desk.market.fill(OPEN, at(FILLED), told=False)
    desk.run('2026-03-03 09:41')
    desk.market.fill(CLOSE, at('2026-03-03 16:00'))
    desk.run('2026-03-03 16:11')
    before = desk.market.sessions

    desk.run('2026-03-03 22:31')

    assert desk.market.sessions == before
    assert desk.results['a1']['missing'] == ['executions', 'prices']


def test_a_closed_port_after_everything_ended_is_no_alarm(desk: Desk):
    """Only the day's late fills and prices are still looked for."""
    closing(desk)
    desk.market.fill(CLOSE, at(LAST + '16:00'))
    desk.run(LAST + '16:01')
    desk.market.port = 'refused the connection'

    assert desk.run(LAST + '18:00') == []
    assert desk.beat['gateway'] == 'the port refused the connection'
