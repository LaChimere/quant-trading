"""The `Submitter` over a real NautilusTrader node with simulated clients (design 4.9).

Every test builds Nautilus's own live node, with its risk and execution
engines. Only the clients that would reach IB Gateway are simulated.
"""

import itertools
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.common.records import IbIds, OrderTerms, OrderType, TimeInForce
from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.nautilus import (
    RISK_DENIALS,
    NautilusSubmitter,
    NodeSettings,
    ib_submitter,
    reason_code,
    require_ignored,
)
from quant_trading.submit.port import (
    NodeStart,
    Outcome,
    Submitter,
    SubmitterError,
)
from tests.simulation.nautilus import (
    ACCEPT_BY_ORDER_ID,
    CANCEL,
    DENY_AFTER_SUBMIT,
    DENY_BEFORE_SUBMIT,
    FILL_FIRST,
    LATE_ACCEPT,
    RAISE,
    REJECT,
    SILENT,
    Received,
    SimulatedVenue,
    simulated_wiring,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

type Run = Callable[..., NautilusSubmitter]

ROOT = Path(__file__).resolve().parents[3]
SPY, QQQ = 756733, 320227571
INSTRUMENTS = {SPY: 'SPY.ARCA', QQQ: 'QQQ.NASDAQ'}
BATCH = 'qt-sim-20261211-1'
PRICES = {SPY: Decimal('500.00'), QQQ: Decimal('400.00')}
LIMIT = Decimal(5000)
SOON = timedelta(seconds=0.3)


def settings(**changes: Any) -> NodeSettings:
    """Return node settings for the two instruments, with some values replaced."""
    values: dict[str, Any] = {
        'instruments': INSTRUMENTS,
        'start_seconds': 10.0,
        'stop_seconds': 10.0,
        **changes,
    }
    return NodeSettings(**values)


def start(**changes: Any) -> NodeStart:
    """Return a start for the batch, with some values replaced."""
    values: dict[str, Any] = {
        'batch_id': BATCH,
        'cutoff': datetime.now(UTC) + timedelta(hours=1),
        'prices': PRICES,
        'max_notional_per_order': LIMIT,
        'kill_switch_is_set': lambda: False,
        'acknowledgment_timeout': timedelta(seconds=5),
        **changes,
    }
    return NodeStart(**values)


def order(
    number: int,
    side: Side = Side.BUY,
    quantity: int = 2,
    *,
    contract_id: int = SPY,
    terms: OrderTerms = MARKET_ON_OPEN,
) -> NewOrder:
    """Return an order of the batch."""
    return NewOrder(f'{BATCH}-{number}', Order(contract_id, side, quantity), terms)


@pytest.fixture
def venue() -> SimulatedVenue:
    """Return a venue that holds the two instruments and accepts every order."""
    return SimulatedVenue(dict(INSTRUMENTS))


@pytest.fixture
def running(venue: SimulatedVenue) -> Iterator[Callable[..., NautilusSubmitter]]:
    """Start a submitter for the test and stop it afterwards, whatever happened."""
    started: list[NautilusSubmitter] = []

    def run(
        node_start: NodeStart | None = None,
        *,
        now: Callable[[], datetime] | None = None,
        **changes: Any,
    ) -> NautilusSubmitter:
        submitter = NautilusSubmitter(
            settings(**changes), simulated_wiring(venue), now=now
        )
        started.append(submitter)
        submitter.start(node_start or start())
        return submitter

    yield run
    for submitter in started:
        submitter.stop()


def test_it_is_a_submitter(venue: SimulatedVenue):
    """The type checkers hold the node to the port here."""
    submitter: Submitter = NautilusSubmitter(settings(), simulated_wiring(venue))

    assert callable(submitter.submit)


def test_an_accepted_order_is_acknowledged_with_its_ids(
    running: Run, venue: SimulatedVenue
):
    """An acceptance carries the client id and the venue order id."""
    result = running().submit(order(1, Side.SELL, 3))

    assert result.outcome is Outcome.ACKNOWLEDGED
    assert result.ids == IbIds(17, 'PERM-9001')
    assert result.note == ''
    assert venue.received == [
        Received(
            f'{BATCH}-1', 'SPY.ARCA', 'SELL', Decimal(3), 'MARKET', 'AT_THE_OPEN', None
        )
    ]


def test_an_acknowledgment_before_a_permanent_id_carries_the_order_id(
    running: Run, venue: SimulatedVenue
):
    """Without a permanent id the venue order id is the order id."""
    venue.answers[f'{BATCH}-1'] = ACCEPT_BY_ORDER_ID

    assert running().submit(order(1)).ids == IbIds(17, '41')


def test_orders_go_out_one_at_a_time_in_the_order_given(
    running: Run, venue: SimulatedVenue
):
    """Each order is answered before the next one leaves."""
    submitter = running()

    results = [
        submitter.submit(order(1, Side.SELL)),
        submitter.submit(order(2, Side.BUY, contract_id=QQQ)),
        submitter.submit(order(3, Side.BUY)),
    ]

    assert [result.outcome for result in results] == [Outcome.ACKNOWLEDGED] * 3
    assert [result.ids for result in results] == [
        IbIds(17, 'PERM-9001'),
        IbIds(17, 'PERM-9002'),
        IbIds(17, 'PERM-9003'),
    ]
    assert [(seen.client_order_id, seen.instrument_id) for seen in venue.received] == [
        (f'{BATCH}-1', 'SPY.ARCA'),
        (f'{BATCH}-2', 'QQQ.NASDAQ'),
        (f'{BATCH}-3', 'SPY.ARCA'),
    ]


@pytest.mark.parametrize(
    ('terms', 'order_type', 'time_in_force', 'price'),
    [
        (MARKET_ON_OPEN, 'MARKET', 'AT_THE_OPEN', None),
        (OrderTerms(OrderType.MARKET, TimeInForce.DAY), 'MARKET', 'DAY', None),
        (
            OrderTerms(OrderType.LIMIT, TimeInForce.OPENING_AUCTION, Decimal('499.50')),
            'LIMIT',
            'AT_THE_OPEN',
            Decimal('499.50'),
        ),
        (
            OrderTerms(OrderType.LIMIT, TimeInForce.DAY, Decimal('499.5')),
            'LIMIT',
            'DAY',
            Decimal('499.5'),
        ),
        (
            OrderTerms(OrderType.MARKET_ON_CLOSE, TimeInForce.DAY),
            'MARKET',
            'AT_THE_CLOSE',
            None,
        ),
        (
            OrderTerms(OrderType.LIMIT_ON_CLOSE, TimeInForce.DAY, Decimal('499.51')),
            'LIMIT',
            'AT_THE_CLOSE',
            Decimal('499.51'),
        ),
    ],
)
def test_each_kind_of_order_reaches_the_venue_as_nautilus_names_it(
    running: Run,
    venue: SimulatedVenue,
    terms: OrderTerms,
    order_type: str,
    time_in_force: str,
    price: Decimal | None,
):
    """The six kinds of order map to Nautilus order types and times in force."""
    result = running().submit(order(1, terms=terms))

    assert result.outcome is Outcome.ACKNOWLEDGED
    (seen,) = venue.received
    assert (seen.order_type, seen.time_in_force, seen.price) == (
        order_type,
        time_in_force,
        price,
    )


def test_an_order_worth_exactly_the_limit_passes_and_one_above_is_denied(
    running: Run, venue: SimulatedVenue
):
    """Nautilus's risk engine holds the limit; a denied order reaches no venue."""
    submitter = running()

    at_the_limit = submitter.submit(order(1, quantity=10))
    above = submitter.submit(order(2, quantity=11))

    assert at_the_limit.outcome is Outcome.ACKNOWLEDGED
    assert above.outcome is Outcome.DENIED
    assert above.ids is None
    assert above.note == 'Nautilus denied the order: NOTIONAL_EXCEEDS_MAX_PER_ORDER'
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_the_limit_holds_for_a_sell_too(running: Run, venue: SimulatedVenue):
    """The limit is on the value of an order, whichever side it is on."""
    result = running().submit(order(1, Side.SELL, 11))

    assert result.outcome is Outcome.DENIED
    assert venue.received == []


def test_the_limit_is_measured_at_the_batch_price_of_each_instrument(running: Run):
    """Each instrument is valued at its own price of the batch."""
    submitter = running()

    spy = submitter.submit(order(1, quantity=10))
    qqq = submitter.submit(order(2, quantity=12, contract_id=QQQ))
    more = submitter.submit(order(3, quantity=13, contract_id=QQQ))

    assert [spy.outcome, qqq.outcome, more.outcome] == [
        Outcome.ACKNOWLEDGED,
        Outcome.ACKNOWLEDGED,
        Outcome.DENIED,
    ]


@pytest.mark.parametrize(
    ('price', 'outcome'),
    [
        ('499.991', Outcome.ACKNOWLEDGED),
        ('500.000000', Outcome.ACKNOWLEDGED),
        ('500.0001', Outcome.DENIED),
    ],
)
def test_a_price_finer_than_the_instrument_is_rounded_up_for_the_limit(
    running: Run, price: str, outcome: Outcome
):
    """The node's limit is never looser than the batch's own arithmetic."""
    prices = {SPY: Decimal(price)}

    result = running(start(prices=prices)).submit(order(1, quantity=10))

    assert result.outcome is outcome


def test_a_limit_price_finer_than_the_instrument_is_denied(
    running: Run, venue: SimulatedVenue
):
    """Nautilus denies a limit price the instrument cannot have."""
    terms = OrderTerms(OrderType.LIMIT, TimeInForce.DAY, Decimal('499.555'))

    result = running().submit(order(1, terms=terms))

    assert result.outcome is Outcome.DENIED
    assert result.note == 'Nautilus denied the order: PRICE_PRECISION_EXCEEDS_MAXIMUM'
    assert venue.received == []


@pytest.mark.parametrize(
    ('answer', 'event'), [(REJECT, 'OrderRejected'), (CANCEL, 'OrderCanceled')]
)
def test_a_rejection_or_a_cancel_leaves_the_order_unknown(
    running: Run, venue: SimulatedVenue, answer: str, event: str
):
    """Only IB's own record makes such an order final (design 4.1)."""
    venue.answers[f'{BATCH}-1'] = answer

    result = running().submit(order(1))

    assert result.outcome is Outcome.UNKNOWN
    assert result.ids is None
    assert result.note == f'the node reported {event} before an acknowledgment'


def test_no_answer_in_time_leaves_the_order_unknown(
    running: Run, venue: SimulatedVenue
):
    """The order did leave; what became of it is not known."""
    venue.answers[f'{BATCH}-1'] = SILENT
    submitter = running(start(acknowledgment_timeout=SOON))

    result = submitter.submit(order(1))

    assert result.outcome is Outcome.UNKNOWN
    assert result.note == 'no answer from the node within the acknowledgment timeout'
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


@pytest.mark.parametrize('answer', [REJECT, SILENT])
def test_nothing_is_sent_after_an_order_that_was_not_acknowledged(
    running: Run, venue: SimulatedVenue, answer: str
):
    """The batch stops at the first order without an acknowledgment."""
    venue.answers[f'{BATCH}-1'] = answer
    submitter = running(start(acknowledgment_timeout=SOON))
    submitter.submit(order(1))

    result = submitter.submit(order(2))

    assert result.outcome is Outcome.NOT_SENT
    assert result.note == f'order {BATCH}-1 was not acknowledged'
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_nothing_is_sent_after_a_denial(running: Run, venue: SimulatedVenue):
    """A denial ends the sending as well."""
    submitter = running()
    submitter.submit(order(1, quantity=11))

    assert submitter.submit(order(2)).outcome is Outcome.NOT_SENT
    assert venue.received == []


def test_an_order_at_or_after_the_cutoff_is_not_sent(
    running: Run, venue: SimulatedVenue
):
    """The cutoff is asked before the hand-over to the node."""
    cutoff = datetime(2026, 12, 14, 14, 28, tzinfo=UTC)
    clock = iter([cutoff - timedelta(seconds=1), cutoff, cutoff + timedelta(hours=1)])
    submitter = running(start(cutoff=cutoff), now=lambda: next(clock))

    in_time = submitter.submit(order(1))
    at_the_cutoff = submitter.submit(order(2))

    # The first order asked the clock twice: before the hand-over and in the node.
    assert in_time.outcome is Outcome.NOT_SENT
    assert in_time.note == 'the cutoff has passed'
    assert at_the_cutoff.outcome is Outcome.NOT_SENT
    assert venue.received == []


def test_the_cutoff_is_asked_again_inside_the_node(running: Run, venue: SimulatedVenue):
    """The node asks the clock once more right before the order leaves."""
    cutoff = datetime(2026, 12, 14, 14, 28, tzinfo=UTC)
    before = cutoff - timedelta(seconds=1)
    clock = itertools.chain([before, before, before, cutoff], itertools.repeat(cutoff))
    submitter = running(start(cutoff=cutoff), now=lambda: next(clock))

    first = submitter.submit(order(1))
    second = submitter.submit(order(2))

    assert first.outcome is Outcome.ACKNOWLEDGED
    assert (second.outcome, second.note) == (Outcome.NOT_SENT, 'the cutoff has passed')
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_the_kill_switch_is_read_before_every_order_and_ends_the_sending(
    running: Run, venue: SimulatedVenue
):
    """A set flag stops that order and, also once cleared, every later one."""
    flag = iter([False, True, False])
    submitter = running(start(kill_switch_is_set=lambda: next(flag)))

    results = [submitter.submit(order(number)) for number in (1, 2, 3)]

    assert [result.outcome for result in results] == [
        Outcome.ACKNOWLEDGED,
        Outcome.NOT_SENT,
        Outcome.NOT_SENT,
    ]
    assert results[1].note == 'the kill switch is set'
    assert results[2].note == f'order {BATCH}-2 was not sent: the kill switch is set'
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_stopping_cancels_nothing_and_can_be_repeated(
    running: Run, venue: SimulatedVenue
):
    """An acknowledged order stays at the venue when the node ends."""
    submitter = running()
    submitter.submit(order(1))

    submitter.stop()
    submitter.stop()

    assert venue.cancels == []


def test_stopping_with_an_unanswered_order_still_ends_the_node(
    running: Run, venue: SimulatedVenue
):
    """Nautilus's complaint about the open submission does not keep the node up."""
    venue.answers[f'{BATCH}-1'] = SILENT
    submitter = running(start(acknowledgment_timeout=SOON))
    submitter.submit(order(1))

    submitter.stop()

    assert venue.cancels == []


def test_a_stopped_submitter_takes_no_order_and_one_can_start_again(running: Run):
    """A second node can run in the same process after the first ended."""
    submitter = running()
    submitter.stop()

    with pytest.raises(SubmitterError, match='not started'):
        submitter.submit(order(1))

    assert running().submit(order(1)).outcome is Outcome.ACKNOWLEDGED


def test_it_starts_once(running: Run):
    """One submitter serves one batch."""
    submitter = running()

    with pytest.raises(SubmitterError, match='already started'):
        submitter.start(start())


@pytest.mark.parametrize(
    ('loaded', 'problem'),
    [
        (
            {SPY: 'SPY.NYSE', QQQ: 'QQQ.NASDAQ'},
            'the node loaded no instrument SPY.ARCA',
        ),
        (
            {QQQ: 'SPY.ARCA', SPY: 'QQQ.NASDAQ'},
            f'instrument SPY.ARCA is not contract {SPY}',
        ),
        (
            {SPY: 'SPY.ARCA', 4391: 'QQQ.NASDAQ'},
            f'instrument QQQ.NASDAQ is not contract {QQQ}',
        ),
    ],
)
def test_a_node_whose_instrument_is_another_contract_does_not_start(
    running: Run, venue: SimulatedVenue, loaded: dict[int, str], problem: str
):
    """An instrument id must name the contract the configuration says it does."""
    venue.instruments = loaded

    with pytest.raises(SubmitterError, match=problem):
        running()

    assert venue.received == []


def test_only_the_instruments_with_a_price_are_needed(
    running: Run, venue: SimulatedVenue
):
    """An instrument the batch does not trade is not loaded."""
    venue.instruments = {SPY: 'SPY.ARCA'}

    result = running(start(prices={SPY: PRICES[SPY]})).submit(order(1))

    assert result.outcome is Outcome.ACKNOWLEDGED


def test_a_contract_without_a_configured_instrument_does_not_start(running: Run):
    """The risk limit could not be set for such a contract."""
    with pytest.raises(SubmitterError, match=r'no Nautilus instrument id .* \[4391\]'):
        running(start(prices={**PRICES, 4391: Decimal(10)}))


def test_a_refused_connection_does_not_start_and_says_no_more_than_that(
    running: Run, venue: SimulatedVenue
):
    """The message carries the kind of failure and none of Nautilus's text."""
    venue.connects = False

    with pytest.raises(SubmitterError) as caught:
        running()

    assert (
        str(caught.value) == 'the node did not start: running it failed (RuntimeError)'
    )


def test_a_node_that_is_not_ready_in_time_does_not_start_and_is_ended(
    running: Run, venue: SimulatedVenue
):
    """A node that is too slow is stopped, and the next one can start."""
    venue.connect_seconds = 5

    with pytest.raises(SubmitterError, match=r'not ready within 0\.3 seconds'):
        running(start_seconds=0.3)

    venue.connect_seconds = 0
    assert running().submit(order(1)).outcome is Outcome.ACKNOWLEDGED


def test_an_order_of_another_batch_or_given_twice_is_a_mistake(
    running: Run, venue: SimulatedVenue
):
    """These are the caller's mistakes and raise instead of answering."""
    submitter = running()
    submitter.submit(order(1))

    with pytest.raises(ValueError, match='already handed over'):
        submitter.submit(order(1))
    with pytest.raises(ValueError, match='not of batch'):
        submitter.submit(
            NewOrder('qt-sim-20261211-2-1', Order(SPY, Side.BUY, 1), MARKET_ON_OPEN)
        )

    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_nothing_is_written_to_the_screen(
    running: Run, venue: SimulatedVenue, capfd: pytest.CaptureFixture[str]
):
    """Without a log directory Nautilus prints nothing at all."""
    venue.answers[f'{BATCH}-2'] = REJECT
    submitter = running()
    submitter.submit(order(1))
    submitter.submit(order(2))
    submitter.stop()

    assert capfd.readouterr() == ('', '')


def test_a_fill_before_any_acknowledgment_leaves_the_order_unknown(
    running: Run, venue: SimulatedVenue
):
    """The order is at the venue for certain; IB's record is what settles it."""
    venue.answers[f'{BATCH}-1'] = FILL_FIRST
    submitter = running()

    result = submitter.submit(order(1))

    assert result.outcome is Outcome.UNKNOWN
    assert result.note == 'the node reported OrderFilled before an acknowledgment'
    assert submitter.submit(order(2)).outcome is Outcome.NOT_SENT


def test_a_denial_from_past_the_risk_engine_is_not_final(
    running: Run, venue: SimulatedVenue
):
    """Only the risk engine's own denial shows that nothing left the process."""
    venue.answers[f'{BATCH}-1'] = DENY_BEFORE_SUBMIT

    result = running().submit(order(1))

    assert result.outcome is Outcome.UNKNOWN
    assert result.note == (
        "the node reported OrderDenied that is not the risk engine's: SUBMIT_FAILED"
    )


def test_the_denials_that_are_final_are_the_risk_engines_codes():
    """A code another component can give, `SUBMIT_FAILED` above all, is not among them."""
    assert {'NOTIONAL_EXCEEDS_MAX_PER_ORDER', 'PRICE_PRECISION_EXCEEDS_MAXIMUM'} < (
        RISK_DENIALS
    )
    assert not RISK_DENIALS & {
        'SUBMIT_FAILED',
        'VALIDATION_FAILED',
        'UNSUPPORTED_ORDER_TYPE',
        'NO_EXECUTION_CLIENT',
        'CLIENT_VENUE_MISMATCH',
    }


@pytest.mark.parametrize('answer', [DENY_AFTER_SUBMIT, RAISE])
def test_a_send_that_fails_inside_the_execution_client_leaves_the_order_unknown(
    running: Run, venue: SimulatedVenue, answer: str
):
    """A denial after the order was submitted, or an error while sending, is no denial."""
    venue.answers[f'{BATCH}-1'] = answer
    submitter = running(start(acknowledgment_timeout=SOON))

    result = submitter.submit(order(1))

    assert result.outcome is Outcome.UNKNOWN
    assert submitter.submit(order(2)).outcome is Outcome.NOT_SENT
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_an_acknowledgment_that_comes_too_late_changes_nothing(
    running: Run, venue: SimulatedVenue
):
    """The order stays unknown and nothing more is sent, also after the late answer."""
    venue.answers[f'{BATCH}-1'] = LATE_ACCEPT
    venue.late_seconds = 2.6
    submitter = running(start(acknowledgment_timeout=SOON))

    result = submitter.submit(order(1))
    time.sleep(0.6)
    after = submitter.submit(order(2))

    assert result.outcome is Outcome.UNKNOWN
    assert after.outcome is Outcome.NOT_SENT
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_a_wait_longer_than_nautilus_checks_an_order_in_flight_ends_as_unknown(
    running: Run, venue: SimulatedVenue
):
    """Nautilus asks about an unanswered order after five seconds; nothing is resent."""
    venue.answers[f'{BATCH}-1'] = SILENT
    submitter = running(start(acknowledgment_timeout=timedelta(seconds=6)))

    result = submitter.submit(order(1))
    submitter.stop()

    assert result.outcome is Outcome.UNKNOWN
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']
    assert venue.cancels == []


def test_a_node_that_ends_while_an_order_waits_leaves_it_unknown(
    running: Run, venue: SimulatedVenue
):
    """The wait ends with the node, well before the acknowledgment timeout."""
    venue.answers[f'{BATCH}-1'] = SILENT
    submitter = running(start(acknowledgment_timeout=timedelta(seconds=60)))
    stopper = threading.Timer(0.3, submitter.stop)
    stopper.start()
    began = time.monotonic()

    result = submitter.submit(order(1))
    stopper.join()

    assert result.outcome is Outcome.UNKNOWN
    assert time.monotonic() - began < 30
    assert venue.cancels == []


def test_an_account_with_a_position_and_a_resting_order_starts_and_touches_neither(
    running: Run, venue: SimulatedVenue
):
    """Startup reconciliation only reads: nothing is sent and nothing is cancelled."""
    venue.positions = {'SPY.ARCA': (5, Decimal('480.00'))}
    venue.resting = {'qt-paper-buy-1': 'SPY.ARCA', 'by-hand': 'QQQ.NASDAQ'}

    result = running().submit(order(1))

    assert result.outcome is Outcome.ACKNOWLEDGED
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']
    assert venue.cancels == []


def test_a_position_reported_without_an_average_price_keeps_the_node_from_starting(
    running: Run, venue: SimulatedVenue
):
    """Nautilus stops its startup on such a report.

    Whether IB's adapter always sends the price is for a Gateway to show
    (design 4.9, reading 13).
    """
    venue.positions = {'SPY.ARCA': (5, None)}

    with pytest.raises(SubmitterError, match='running it failed'):
        running()

    assert venue.received == []


def test_an_order_whose_id_the_venue_already_holds_is_not_sent_again(
    running: Run, venue: SimulatedVenue
):
    """Nautilus knows the id from its startup read; the hand-over ends as unknown."""
    venue.resting = {f'{BATCH}-1': 'SPY.ARCA'}
    submitter = running(start(acknowledgment_timeout=SOON))

    result = submitter.submit(order(1))

    assert result.outcome is Outcome.UNKNOWN
    assert venue.received == []
    assert submitter.submit(order(2)).outcome is Outcome.NOT_SENT


def test_a_second_node_in_the_process_does_not_start_while_the_first_runs(
    running: Run, venue: SimulatedVenue
):
    """One node per process at a time; the first is not disturbed."""
    first = running()

    with pytest.raises(SubmitterError, match='building it failed'):
        running()

    assert first.submit(order(1)).outcome is Outcome.ACKNOWLEDGED
    assert [seen.client_order_id for seen in venue.received] == [f'{BATCH}-1']


def test_the_reason_a_start_failed_survives_a_stop_that_fails_too(
    venue: SimulatedVenue,
):
    """Both are in the message, the start's first."""
    venue.connect_seconds = 1.5
    submitter = NautilusSubmitter(
        settings(start_seconds=0.2, stop_seconds=0.05), simulated_wiring(venue)
    )

    with pytest.raises(SubmitterError) as caught:
        submitter.start(start())

    assert str(caught.value) == (
        'the node did not start: not ready within 0.2 seconds; '
        'the node did not stop in time'
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            submitter.stop()
        except SubmitterError:
            time.sleep(0.1)
        else:
            break
    submitter.stop()


_UNSTOPPED_RUN = """
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.nautilus import NautilusSubmitter, NodeSettings
from quant_trading.submit.port import NodeStart
from tests.simulation import nautilus as simulated

venue = simulated.SimulatedVenue({756733: 'SPY.ARCA'})
submitter = NautilusSubmitter(
    NodeSettings({756733: 'SPY.ARCA'}, 10, 10), simulated.simulated_wiring(venue)
)
submitter.start(
    NodeStart(
        'qt-sim-20261211-1',
        datetime.now(UTC) + timedelta(hours=1),
        {756733: Decimal('500.00')},
        Decimal(5000),
        lambda: False,
        timedelta(seconds=5),
    )
)
order = NewOrder('qt-sim-20261211-1-1', Order(756733, Side.BUY, 1), MARKET_ON_OPEN)
print(submitter.submit(order).outcome, len(venue.cancels))
"""


def test_a_process_that_ends_without_stopping_the_node_ends_all_the_same():
    """The node's thread does not keep the process alive, and cancels nothing."""
    result = subprocess.run(  # noqa: S603 - a fixed script, no outside input
        [sys.executable, '-c', _UNSTOPPED_RUN],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0
    assert result.stdout.split() == ['acknowledged', '0']


def test_a_log_directory_git_could_commit_is_refused(tmp_path: Path):
    """Outside a work tree, or ignored by it, is fine; anything else is not."""
    git = shutil.which('git')
    assert git is not None
    require_ignored(tmp_path / 'logs')
    subprocess.run([git, 'init', '-q', str(tmp_path)], check=True)  # noqa: S603
    (tmp_path / '.gitignore').write_text('kept/\n', encoding='utf-8')

    require_ignored(tmp_path / 'kept' / 'node_logs')
    with pytest.raises(SubmitterError, match='git does not ignore it'):
        require_ignored(tmp_path / 'logs')
    with pytest.raises(SubmitterError, match='git does not ignore it'):
        require_ignored(tmp_path)


def test_a_node_with_a_log_directory_git_could_commit_does_not_start(
    tmp_path: Path, venue: SimulatedVenue
):
    """The check comes before anything is built."""
    git = shutil.which('git')
    assert git is not None
    subprocess.run([git, 'init', '-q', str(tmp_path)], check=True)  # noqa: S603
    submitter = NautilusSubmitter(
        settings(log_directory=tmp_path / 'logs'), simulated_wiring(venue)
    )

    with pytest.raises(SubmitterError, match='git does not ignore it'):
        submitter.start(start())

    assert not (tmp_path / 'logs').exists()


_LOGGED_RUN = """
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.nautilus import NautilusSubmitter, NodeSettings
from quant_trading.submit.port import NodeStart
from tests.simulation import nautilus as simulated

venue = simulated.SimulatedVenue(
    {756733: 'SPY.ARCA'}, answers={'qt-sim-20261211-1-2': simulated.SILENT}
)
submitter = NautilusSubmitter(
    NodeSettings({756733: 'SPY.ARCA'}, 10, 10, Path(sys.argv[1])),
    simulated.simulated_wiring(venue),
)
submitter.start(
    NodeStart(
        'qt-sim-20261211-1',
        datetime.now(UTC) + timedelta(hours=1),
        {756733: Decimal('500.00')},
        Decimal(5000),
        lambda: False,
        timedelta(seconds=0.3),
    )
)
for number in (1, 2):
    order = NewOrder(
        f'qt-sim-20261211-1-{number}', Order(756733, Side.BUY, 1), MARKET_ON_OPEN
    )
    print(submitter.submit(order).outcome)
submitter.stop()
"""


def test_with_a_log_directory_nautilus_logs_to_a_file_and_errors_to_the_error_stream(
    tmp_path: Path,
):
    """Nautilus sets its logging once per process, so this runs in one of its own."""
    result = subprocess.run(  # noqa: S603 - a fixed script, no outside input
        [sys.executable, '-c', _LOGGED_RUN, str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )

    (log,) = tmp_path.iterdir()
    assert 'qt-sim-20261211-1-1' in log.read_text(encoding='utf-8')
    assert result.stdout.split() == ['acknowledged', 'unknown']
    # Nautilus writes its error lines to the error stream whatever the screen's
    # level is; here it is the complaint about the order left without an answer.
    lines = result.stderr.splitlines()
    assert lines
    assert all('[ERROR]' in line for line in lines)


@pytest.mark.parametrize(
    ('reason', 'code'),
    [
        ('NOTIONAL_EXCEEDS_MAX_PER_ORDER: max=1 USD', 'NOTIONAL_EXCEEDS_MAX_PER_ORDER'),
        ('INSTRUMENT_NOT_FOUND', 'INSTRUMENT_NOT_FOUND'),
        ('Order for account DU0000001 refused', 'no reason code'),
        ('account DU0000001: refused', 'no reason code'),
        ('', 'no reason code'),
        ('lower_case: text', 'no reason code'),
    ],
)
def test_only_the_code_of_a_denial_is_kept(reason: str, code: str):
    """Free text of a denial could name the account, so it is dropped."""
    assert reason_code(reason) == code


def test_the_ib_node_does_not_start_without_a_gateway():
    """Nautilus's own IB clients are built and fail to connect; nothing is sent."""
    from quant_trading.broker.ib import Connection

    connection = Connection('127.0.0.1', 1, 17, 'DU0000001', 2.0, 2.0)
    submitter = ib_submitter(connection, settings())

    with pytest.raises(SubmitterError) as caught:
        submitter.start(start())

    assert (
        str(caught.value) == 'the node did not start: running it failed (RuntimeError)'
    )
    assert 'DU0000001' not in str(caught.value)
