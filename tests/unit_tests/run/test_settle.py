"""Step a of a run: what IB's records make of an unfinished order (design 4.1, 4.7)."""

import dataclasses
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.broker.flex import FlexError, FlexReport, FlexTrade
from quant_trading.broker.port import (
    AccountSummary,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
)
from quant_trading.ledger.store import (
    MARKET_ON_OPEN,
    Ledger,
    NewBatch,
    NewOrder,
    OrderTerms,
    OrderType,
    OrderUpdate,
    TimeInForce,
)
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import BatchState, OrderState, Source
from quant_trading.run.settle import FlexAccess, Settled, settle
from tests.simulation.broker import SimulatedBroker, SimulatedIb, save

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
SPY = 756733
BATCH = 'qt-paper-20261204-1'
REF = f'{BATCH}-1'
QUANTITY = 10
OPENS = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
BEFORE, AFTER = OPENS - timedelta(days=1), OPENS + timedelta(hours=2)
RESTING = BrokerOrder(
    REF, 900001, 5, 17, SPY, Side.BUY, QUANTITY, 'MKT', 'OPG', 'PreSubmitted', 0
)
EXECUTION = BrokerExecution(
    '0000e0d5.6596b4c1.01.01',
    REF,
    900001,
    5,
    17,
    SPY,
    Side.BUY,
    QUANTITY,
    QUANTITY,
    Decimal('431.00'),
    OPENS,
)


NEXT_DAY = OPENS + timedelta(days=1)
PERIOD_DAYS = 7


class Flex:
    """A Flex source that answers with what a test gave it and counts the asking."""

    def __init__(self) -> None:
        """Start as an installation without a Flex query."""
        self.answer: FlexReport | FlexError = FlexError('no Flex query is set up')
        self.asked = 0

    def report(self, account: str) -> FlexReport:
        """Return the report or raise the failure."""
        assert account == ACCOUNT
        self.asked += 1
        if isinstance(self.answer, FlexError):
            raise self.answer
        return self.answer


def trade(execution: BrokerExecution = EXECUTION, /, **changes: object) -> FlexTrade:
    """Return an execution as the Flex report shows it."""
    shown = FlexTrade(
        execution.execution_id,
        execution.order_ref,
        execution.contract_id,
        execution.side,
        execution.quantity,
        execution.price,
        execution.at,
        execution.at.date(),
    )
    return dataclasses.replace(shown, **changes)


def report(*trades: FlexTrade, generated: datetime = NEXT_DAY) -> FlexReport:
    """Return a report of the week up to the fill session."""
    return FlexReport(date(2026, 12, 1), date(2026, 12, 7), generated, trades)


def done(status: str, filled: int, **changes: object) -> BrokerOrder:
    """Return the order as IB lists it once completed."""
    return dataclasses.replace(
        RESTING, status=status, filled_quantity=filled, **changes
    )


class Desk:
    """A ledger with one sent order, and a simulated IB to settle it against."""

    def __init__(
        self, folder: Path, *, sent: bool = True, terms: OrderTerms = MARKET_ON_OPEN
    ) -> None:
        """Store one batch of one buy and mark it sent."""
        self.ledger = Ledger.create(folder / 'ledger.sqlite')
        self.path = folder / 'ib.json'
        self.settled = Settled((), (), (), (), ())
        self.flex = Flex()
        self.ib = SimulatedIb(
            [ACCOUNT],
            AccountSummary('INDIVIDUAL', 'USD', Decimal(50000), Decimal(50000), None),
        )
        prepared = BEFORE - timedelta(hours=2)
        self.ledger.create_batch(
            NewBatch(
                batch_id=BATCH,
                account=ACCOUNT,
                manual=False,
                evaluation_day=date(2026, 12, 4),
                fill_session=date(2026, 12, 7),
                cutoff=OPENS - timedelta(minutes=2),
                capital=Decimal(20000),
                config_version=1,
                config_hash='0' * 64,
                snapshots=(),
                targets=(),
                orders=(NewOrder(REF, Order(SPY, Side.BUY, QUANTITY), terms),),
            ),
            at=prepared,
        )
        if sent:
            self.ledger.set_batch_state(BATCH, BatchState.APPROVED, at=prepared)
            self.ledger.plan_orders(BATCH, at=prepared)

    def settle(self, now: datetime) -> tuple[str, ...]:
        """Run step a at a moment and return what it says needs the owner."""
        save(self.ib, self.path)
        broker = SimulatedBroker(self.path, ACCOUNT)
        broker.connect()
        flex = FlexAccess(self.flex, ACCOUNT, PERIOD_DAYS)
        self.settled = settle(self.ledger, ACCOUNT, broker, (flex, now))
        return self.settled.needs_owner

    @property
    def order(self) -> tuple[OrderState | None, int]:
        """Return the order's state and filled quantity."""
        record = self.ledger.order(REF)
        return record.state, record.filled_quantity


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    """Open a desk whose order was planned and may or may not have reached IB."""
    return Desk(tmp_path)


def test_an_order_listed_open_is_working_and_gets_its_ids(desk: Desk):
    """The first row of the recovery table, with the ids from IB's record."""
    desk.ib.open_orders = [RESTING]

    assert desk.settle(BEFORE) == ()

    assert desk.order == (OrderState.SUBMITTED, 0)
    assert desk.ledger.order(REF).venue_order_id == 'PERM-900001'
    assert desk.settled.unfinished == (f'{REF} is submitted',)
    assert not desk.settled.clean


def test_an_order_ib_does_not_list_waits_as_submit_unknown(desk: Desk):
    """Nothing covers its fill session, so nothing settles it."""
    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_filled_order_is_settled_from_the_api_on_the_session_day(desk: Desk):
    """IB lists it completed and the executions add up to its filled quantity."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]
    desk.ib.executions = [EXECUTION]
    desk.ib.positions = {SPY: QUANTITY}

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert desk.settled.clean
    assert desk.settled.closed_batches == (BATCH,)
    assert [fill.origin for fill in desk.ledger.fills(REF)] == ['api']


def test_executions_short_of_ibs_filled_quantity_do_not_cover_the_session(desk: Desk):
    """On a later day the API shows no execution; the order waits for another source."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)


def test_an_order_ib_calls_filled_is_not_settled_as_unfilled(desk: Desk):
    """A filled order that IB reports with a zero quantity waits; it is not expired."""
    desk.ib.completed_orders = [done('Filled', 0)]

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_fill_stored_earlier_still_counts_when_the_api_no_longer_shows_it(desk: Desk):
    """The ledger's fills are part of the merge."""
    desk.ib.open_orders = [RESTING]
    desk.ib.executions = [
        dataclasses.replace(EXECUTION, quantity=4, cumulative_quantity=4)
    ]
    desk.settle(AFTER)
    assert desk.order == (OrderState.PARTIALLY_FILLED, 4)

    desk.ib.open_orders, desk.ib.executions = [], []
    desk.ib.completed_orders = [done('Cancelled', 4)]
    desk.ib.positions = {SPY: 4}
    assert desk.settle(AFTER + timedelta(days=1)) == ()

    assert desk.order == (OrderState.EXPIRED, 4)


@pytest.mark.parametrize(
    ('cancel_recorded', 'state'),
    [(True, OrderState.CANCELLED), (False, OrderState.EXPIRED)],
)
def test_a_cancel_seen_before_the_fill_session_settles_at_once(
    desk: Desk, *, cancel_recorded: bool, state: OrderState
):
    """Cancelled if the program asked for it, expired if it was cancelled by hand."""
    if cancel_recorded:
        desk.ledger.record_cancel_request(REF, at=BEFORE - timedelta(minutes=5))
    desk.ib.completed_orders = [done('Cancelled', 0)]

    assert desk.settle(BEFORE) == ()

    assert desk.order == (state, 0)
    assert desk.settled.closed_batches == (BATCH,)
    assert desk.ledger.batches_owing_flex(ACCOUNT) == []


@pytest.mark.parametrize(
    ('change', 'says'),
    [
        (
            {'open': [RESTING], 'completed': [done('Cancelled', 0, perm_id=900002)]},
            'more than one permanent id',
        ),
        ({'completed': [done('Filled', 10), done('Filled', 10)]}, 'more than once'),
        (
            {'open': [dataclasses.replace(RESTING, side=Side.SELL)]},
            'another contract or side',
        ),
        (
            {'open': [dataclasses.replace(RESTING, contract_id=5)]},
            'another contract or side',
        ),
        (
            {'executions': [dataclasses.replace(EXECUTION, side=Side.SELL)]},
            'on the other side',
        ),
        (
            {'executions': [dataclasses.replace(EXECUTION, contract_id=5)]},
            'in another contract',
        ),
        ({'open': [dataclasses.replace(RESTING, quantity=500)]}, 'another quantity'),
        ({'completed': [done('Cancelled', 0, quantity=500)]}, 'another quantity'),
        (
            {'executions': [dataclasses.replace(EXECUTION, quantity=11)]},
            'exceed the order quantity',
        ),
        (
            {'executions': [dataclasses.replace(EXECUTION, execution_id='x')]},
            'does not end in a period',
        ),
        (
            {
                'executions': [
                    EXECUTION,
                    dataclasses.replace(EXECUTION, price=Decimal(1)),
                ]
            },
            'stored with other contents',
        ),
    ],
)
def test_records_that_contradict_the_order_go_to_the_owner(
    desk: Desk, change: dict[str, list[Any]], says: str
):
    """The order keeps its state, and the run names it with the reason."""
    desk.ib.open_orders = change.get('open', [])
    desk.ib.completed_orders = change.get('completed', [])
    desk.ib.executions = change.get('executions', [])

    (line,) = desk.settle(AFTER)

    assert line.startswith(f'{REF}: ')
    assert says in line
    assert desk.order == (OrderState.PLANNED, 0)
    assert desk.settled.unfinished == ()
    assert not desk.settled.clean


def test_a_batch_left_prepared_by_an_ended_run_is_stopped(tmp_path: Path):
    """The caller holds the run lock, so the run that prepared it has ended."""
    desk = Desk(tmp_path, sent=False)

    assert desk.settle(BEFORE) == ()

    assert desk.ledger.batch(BATCH).state is BatchState.STOPPED
    assert desk.settled.stopped_batches == (BATCH,)
    assert desk.settled.clean


def test_negative_cash_and_a_foreign_position_are_differences_recorded_once(
    tmp_path: Path,
):
    """Each is recorded when found and only listed again by the next run."""
    desk = Desk(tmp_path, sent=False)
    desk.ib.positions = {SPY: 3}
    desk.ib.summary = dataclasses.replace(desk.ib.summary, total_cash=Decimal(-1))

    desk.settle(BEFORE)
    first = desk.settled.differences
    desk.settle(AFTER)

    assert first == desk.settled.differences
    assert len(first) == len(desk.ledger.open_differences(ACCOUNT)) == 2
    assert 'cash at IB is below zero' in first


def test_a_read_that_fails_changes_nothing(desk: Desk):
    """Recovery needs all three lists; with one missing no order is touched."""
    desk.ib.open_orders = [RESTING]
    desk.ib.failing = {'executions'}

    with pytest.raises(BrokerError):
        desk.settle(BEFORE)

    assert desk.order == (OrderState.PLANNED, 0)
    assert desk.ledger.order_events(REF)[-1].state is OrderState.PLANNED


def test_a_run_that_failed_after_recovery_is_finished_by_the_next(desk: Desk):
    """What recovery wrote stays; the fill is stored once and the batch closes later."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]
    desk.ib.executions = [EXECUTION]
    desk.ib.positions = {SPY: QUANTITY}
    desk.ib.failing = {'positions'}
    with pytest.raises(BrokerError):
        desk.settle(AFTER)
    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert desk.ledger.batch(BATCH).state is BatchState.SENT

    desk.ib.failing = set()
    assert desk.settle(AFTER + timedelta(hours=1)) == ()

    assert desk.settled.closed_batches == (BATCH,)
    assert len(desk.ledger.fills(REF)) == 1


def test_a_completed_order_without_a_filled_quantity_covers_nothing(desk: Desk):
    """IB's record does not say how much filled, so the order waits."""
    desk.ib.completed_orders = [
        dataclasses.replace(RESTING, status='Cancelled', filled_quantity=None)
    ]

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_completed_order_that_reports_no_quantity_is_still_read(desk: Desk):
    """IB may report zero shares ordered on a completed order."""
    desk.ib.completed_orders = [done('Filled', QUANTITY, quantity=0)]
    desk.ib.executions = [EXECUTION]
    desk.ib.positions = {SPY: QUANTITY}

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)


def test_a_day_orders_time_in_force_ends_with_the_close(tmp_path: Path):
    """An opening-auction order ends with the open, a day order with the close."""
    desk = Desk(tmp_path, terms=OrderTerms(OrderType.MARKET, TimeInForce.DAY))
    desk.ib.completed_orders = [done('Cancelled', 0, time_in_force='DAY')]

    desk.settle(AFTER)
    during = desk.order
    desk.settle(OPENS + timedelta(hours=6, minutes=30))

    assert during == (OrderState.SUBMIT_UNKNOWN, 0)
    assert desk.order == (OrderState.EXPIRED, 0)


def test_a_position_difference_keeps_the_sent_batch_open(desk: Desk):
    """The order is settled, and the batch closes only once the difference is."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]
    desk.ib.executions = [EXECUTION]

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert len(desk.settled.differences) == 1
    assert desk.settled.closed_batches == ()
    assert desk.ledger.batch(BATCH).state is BatchState.SENT


@pytest.mark.parametrize('acknowledged', [True, False])
def test_a_completed_order_without_a_client_id_does_not_contradict_the_ledger(
    desk: Desk, *, acknowledged: bool
):
    """ib_async leaves the client id at zero when IB's message has none."""
    if acknowledged:
        desk.ib.open_orders = [RESTING]
        desk.settle(BEFORE)
        desk.ib.open_orders = []
    desk.ib.completed_orders = [done('Filled', QUANTITY, client_id=0)]
    desk.ib.executions = [EXECUTION]
    desk.ib.positions = {SPY: QUANTITY}

    assert desk.settle(AFTER) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert desk.ledger.order(REF).client_id == (
        RESTING.client_id if acknowledged else None
    )


def owing(desk: Desk) -> list[str]:
    """Return the closed batches that still owe their comparison with Flex."""
    return [batch.batch_id for batch in desk.ledger.batches_owing_flex(ACCOUNT)]


def test_an_order_that_never_reached_ib_expires_once_flex_covers_its_session(
    desk: Desk,
):
    """The report of the next day holds the session and no trade of the order."""
    desk.flex.answer = report()

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.EXPIRED, 0)
    assert desk.settled.clean
    assert desk.settled.notes == ()
    assert desk.settled.closed_batches == (BATCH,)
    assert owing(desk) == []


def test_a_fill_the_api_no_longer_shows_is_read_from_flex(desk: Desk):
    """The order is settled from the report, and its batch has nothing left to compare."""
    desk.flex.answer = report(trade())
    desk.ib.positions = {SPY: QUANTITY}

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert [fill.origin for fill in desk.ledger.fills(REF)] == ['flex']
    assert desk.settled.clean
    assert owing(desk) == []


def test_flex_is_not_asked_on_the_session_day(desk: Desk):
    """A report made on the session's day cannot hold all of its trades."""
    desk.flex.answer = report(generated=AFTER)

    desk.settle(AFTER)

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)
    assert desk.flex.asked == 0


def test_a_report_generated_on_the_session_day_does_not_cover_it(desk: Desk):
    """Read a day later, a report that IB made on the session day still settles nothing."""
    desk.flex.answer = report(generated=AFTER)

    desk.settle(NEXT_DAY)

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)
    assert desk.settled.notes == ()


def test_a_report_whose_period_lacks_the_session_does_not_cover_it(desk: Desk):
    """The owner's query spans other days than the configuration says."""
    desk.flex.answer = FlexReport(date(2026, 12, 8), date(2026, 12, 8), NEXT_DAY, ())

    desk.settle(NEXT_DAY)

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_report_that_cannot_be_read_settles_nothing_and_is_named(desk: Desk):
    """A failed read is not a report without trades."""
    desk.flex.answer = FlexError('the token has expired')

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)
    assert desk.settled.notes == (
        'the Flex report was not read: the token has expired',
    )
    assert desk.flex.asked == 1


def test_an_order_older_than_the_flex_period_goes_to_the_owner(desk: Desk):
    """No report will ever cover its session, so nothing is asked."""
    desk.flex.answer = report()

    needs = desk.settle(OPENS + timedelta(days=PERIOD_DAYS + 1))

    assert needs == (
        f'{REF}: its fill session is older than the Flex period of 7 days',
    )
    assert desk.flex.asked == 0


def test_the_last_day_of_the_flex_period_is_still_read(desk: Desk):
    """The period counts back from the day of the run."""
    late = OPENS + timedelta(days=PERIOD_DAYS)
    desk.flex.answer = FlexReport(date(2026, 12, 7), date(2026, 12, 13), late, ())

    assert desk.settle(late) == ()

    assert desk.order == (OrderState.EXPIRED, 0)


def test_a_flex_trade_without_a_reference_in_the_instrument_goes_to_the_owner(
    desk: Desk,
):
    """It could be the order's fill, so the report cannot say the order did not fill."""
    desk.flex.answer = report(trade(order_ref=''))

    needs = desk.settle(NEXT_DAY)

    assert needs == (
        (
            f'{REF}: the Flex report holds a trade in its instrument on its fill '
            'session without an order reference'
        ),
    )
    assert desk.order == (OrderState.PLANNED, 0)


@pytest.mark.parametrize(
    'changes', [{'contract_id': SPY + 1}, {'day': date(2026, 12, 4)}]
)
def test_a_flex_trade_without_a_reference_elsewhere_is_not_the_orders(
    desk: Desk, changes: dict[str, object]
):
    """Another instrument or another session cannot hold this order's fill."""
    desk.flex.answer = report(trade(order_ref='', **changes))

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.EXPIRED, 0)


@pytest.mark.parametrize(
    ('changes', 'found'),
    [
        ({'side': Side.SELL}, 'is on the other side'),
        ({'contract_id': SPY + 1}, 'is in another contract'),
    ],
)
def test_a_flex_trade_that_contradicts_the_order_goes_to_the_owner(
    desk: Desk, changes: dict[str, object], found: str
):
    """The reference is the order's and the trade is not what was ordered."""
    desk.flex.answer = report(trade(**changes))

    needs = desk.settle(NEXT_DAY)

    assert needs == (f'{REF}: execution {EXECUTION.execution_id} {found}',)


def test_flex_adds_to_a_fill_the_api_gave_and_does_not_store_it_twice(desk: Desk):
    """The API's record of an execution stands, also when Flex words it differently."""
    first = dataclasses.replace(EXECUTION, quantity=4, cumulative_quantity=4)
    second = dataclasses.replace(
        EXECUTION,
        execution_id='0000e0d5.6596b4c2.01.01',
        quantity=6,
        cumulative_quantity=10,
    )
    desk.ib.open_orders = [RESTING]
    desk.ib.executions = [first]
    desk.settle(AFTER)
    desk.ib.open_orders, desk.ib.executions = [], []
    desk.ib.positions = {SPY: QUANTITY}
    desk.flex.answer = report(
        trade(first, at=first.at + timedelta(seconds=1)), trade(second)
    )

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert [fill.origin for fill in desk.ledger.fills(REF)] == ['api', 'flex']
    assert desk.settled.clean
    assert owing(desk) == []


def closed_from_the_api(desk: Desk) -> None:
    """Fill the order and close its batch on the session day, from the API."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]
    desk.ib.executions = [EXECUTION]
    desk.ib.positions = {SPY: QUANTITY}
    desk.settle(AFTER)
    assert owing(desk) == [BATCH]
    assert desk.flex.asked == 0


def test_a_batch_closed_from_the_api_is_compared_with_flex_the_next_day(desk: Desk):
    """The report shows the same execution at the same price."""
    closed_from_the_api(desk)
    desk.flex.answer = report(trade())

    desk.settle(NEXT_DAY)

    assert desk.settled.clean
    assert owing(desk) == []
    assert desk.flex.asked == 1
    desk.settle(NEXT_DAY)
    assert desk.flex.asked == 1


@pytest.mark.parametrize(
    ('trades', 'found'),
    [
        (
            [trade(price=Decimal('431.01'))],
            (
                f'order {REF}: execution 0000e0d5.6596b4c1.01 differs between the '
                'ledger and the Flex report'
            ),
        ),
        (
            [],
            (
                f'order {REF}: execution 0000e0d5.6596b4c1.01 is in the ledger and '
                'not in the Flex report'
            ),
        ),
        (
            [trade(), trade(execution_id='0000e0d5.6596b4c9.01.01')],
            (
                f'order {REF}: execution 0000e0d5.6596b4c9.01 is in the Flex report '
                'and not in the ledger'
            ),
        ),
        (
            [trade(execution_id='0000e0d5.6596b4c1.01.02', price=Decimal('430.90'))],
            (
                f'order {REF}: execution 0000e0d5.6596b4c1.01 differs between the '
                'ledger and the Flex report'
            ),
        ),
        (
            [trade(side=Side.SELL)],
            f'order {REF}: the Flex report shows it in another contract or side',
        ),
    ],
)
def test_what_flex_shows_otherwise_is_a_reconciliation_difference(
    desk: Desk, trades: list[FlexTrade], found: str
):
    """The account is blocked until the owner explains it, and the batch is not compared again."""
    closed_from_the_api(desk)
    desk.flex.answer = report(*trades)

    desk.settle(NEXT_DAY)

    assert desk.settled.differences == (found,)
    assert not desk.settled.clean
    assert owing(desk) == []
    desk.settle(NEXT_DAY)
    assert desk.settled.differences == (found,)
    assert desk.flex.asked == 1


def test_a_closed_batch_keeps_owing_while_flex_cannot_be_read(desk: Desk):
    """The owner is told, and nothing is marked."""
    closed_from_the_api(desk)

    desk.settle(NEXT_DAY)

    assert desk.settled.clean
    assert desk.settled.notes == (
        'the Flex report was not read: no Flex query is set up',
    )
    assert owing(desk) == [BATCH]


def test_a_closed_batch_older_than_the_flex_period_is_not_asked_about(desk: Desk):
    """No report will cover it; it keeps owing until the owner waives it."""
    closed_from_the_api(desk)
    desk.flex.answer = report(trade())

    desk.settle(OPENS + timedelta(days=PERIOD_DAYS + 1))

    assert owing(desk) == [BATCH]
    assert desk.flex.asked == 0
    assert desk.settled.notes == ()


@pytest.mark.parametrize(
    ('trades', 'differences'),
    [
        ([trade()], ()),
        (
            [],
            (f'order {REF}: the ledger counts 10 filled and the Flex report 0',),
        ),
    ],
)
def test_shares_the_owner_recorded_are_compared_with_flex_by_quantity(
    desk: Desk, trades: list[FlexTrade], differences: tuple[str, ...]
):
    """An owner resolution stores no fill, so there is no execution to match."""
    desk.settle(AFTER)
    desk.ledger.set_order_state(
        REF,
        OrderUpdate(OrderState.FILLED, QUANTITY, Source.OWNER, note='seen at IB'),
        at=AFTER,
    )
    desk.ib.positions = {SPY: QUANTITY}
    desk.settle(AFTER)
    assert owing(desk) == [BATCH]
    desk.flex.answer = report(*trades)

    desk.settle(NEXT_DAY)

    assert desk.settled.differences == differences
    assert owing(desk) == []


@pytest.mark.parametrize(
    ('listed', 'said'),
    [(done('Filled', 0), QUANTITY), (done('Cancelled', 4), 4)],
)
def test_flex_without_the_shares_ib_lists_does_not_settle_the_order(
    desk: Desk, listed: BrokerOrder, said: int
):
    """IB's completed order says shares filled; a report without them is not believed."""
    desk.ib.completed_orders = [listed]
    desk.flex.answer = report()

    needs = desk.settle(NEXT_DAY)

    assert needs == (
        f'{REF}: IB lists it with {said} filled and the Flex report adds up to 0',
    )
    assert desk.order == (OrderState.PLANNED, 0)


def test_flex_settles_an_order_ib_still_lists_with_the_same_shares(desk: Desk):
    """The completed order and the report agree; the API's executions are gone."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]
    desk.ib.positions = {SPY: QUANTITY}
    desk.flex.answer = report(trade())

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)
