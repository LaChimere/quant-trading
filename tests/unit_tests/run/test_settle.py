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
from quant_trading.run.settle import AGREED, FlexAccess, Settled, flex_proof, settle
from tests.simulation.broker import SimulatedBroker, SimulatedIb, save

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
SPY = 756733
BATCH = 'qt-paper-20261204-1'
PRIOR = 'qt-paper-20261127-1'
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
        self.period: tuple[date, date] | None = None

    def report(
        self, account: str, *, period: tuple[date, date] | None = None
    ) -> FlexReport:
        """Return the report or raise the failure."""
        assert account == ACCOUNT
        self.asked += 1
        self.period = period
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
        self,
        folder: Path,
        *,
        sent: bool = True,
        terms: OrderTerms = MARKET_ON_OPEN,
        proven: bool = False,
    ) -> None:
        """Store one batch of one buy and mark it sent.

        `proven` puts a closed batch of the week before in front of it, whose
        comparison found the API and Flex agreeing: the proof that the Flex
        query shows the program's trades (design section 4.10).
        """
        self.ledger = Ledger.create(folder / 'ledger.sqlite')
        if proven:
            self._prove()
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

    def _prove(self) -> None:
        """Store last week's batch as closed and compared with Flex."""
        at = OPENS - timedelta(days=7)
        ref = f'{PRIOR}-1'
        self.ledger.create_batch(
            NewBatch(
                batch_id=PRIOR,
                account=ACCOUNT,
                manual=False,
                evaluation_day=date(2026, 11, 27),
                fill_session=date(2026, 11, 30),
                cutoff=at - timedelta(minutes=2),
                capital=Decimal(20000),
                config_version=1,
                config_hash='0' * 64,
                snapshots=(),
                targets=(),
                orders=(NewOrder(ref, Order(SPY, Side.BUY, 1), MARKET_ON_OPEN),),
            ),
            at=at - timedelta(days=2),
        )
        self.ledger.set_batch_state(
            PRIOR, BatchState.APPROVED, at=at - timedelta(days=2)
        )
        self.ledger.plan_orders(PRIOR, at=at - timedelta(days=2))
        # The order's own outcome does not matter here; only the batch's mark does.
        update = OrderUpdate(OrderState.EXPIRED, 0, Source.OWNER, note='invented')
        self.ledger.set_order_state(ref, update, at=at)
        assert self.ledger.close_batch(PRIOR, at=at)
        self.ledger.mark_flex_compared(PRIOR, f'{AGREED} 1 executions', at=at)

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


@pytest.fixture
def proven(tmp_path: Path) -> Desk:
    """Open the same desk on an account whose Flex query is proven to work."""
    return Desk(tmp_path, proven=True)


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


def test_an_execution_with_another_permanent_id_than_the_ledger_holds_is_not_stored(
    desk: Desk,
):
    """The order is gone from IB's lists; the ledger still knows its permanent id."""
    desk.ib.open_orders = [RESTING]
    desk.settle(BEFORE)
    assert desk.ledger.order(REF).venue_order_id == f'PERM-{RESTING.perm_id}'
    desk.ib.open_orders = []
    desk.ib.executions = [dataclasses.replace(EXECUTION, perm_id=RESTING.perm_id + 1)]

    (needs_owner,) = desk.settle(AFTER)

    assert 'more than one permanent id' in needs_owner
    assert desk.ledger.fills(REF) == []


def test_a_read_with_only_the_order_id_leaves_the_permanent_id(desk: Desk):
    """The ledger holds the permanent id; an open row without one changes nothing."""
    desk.ib.open_orders = [RESTING]
    desk.settle(BEFORE)
    desk.ib.open_orders = [dataclasses.replace(RESTING, perm_id=0)]

    assert desk.settle(BEFORE) == ()

    assert desk.ledger.order(REF).venue_order_id == f'PERM-{RESTING.perm_id}'


def test_another_client_id_is_still_refused_when_the_permanent_id_is_held(desk: Desk):
    """An open row with only the order id, under another client id, needs the owner."""
    desk.ib.open_orders = [RESTING]
    desk.settle(BEFORE)
    desk.ib.open_orders = [
        dataclasses.replace(RESTING, perm_id=0, client_id=RESTING.client_id + 1)
    ]

    (needs_owner,) = desk.settle(BEFORE)

    assert f'client id {RESTING.client_id}' in needs_owner


def test_an_executions_permanent_id_is_kept_for_the_next_run(desk: Desk):
    """First only an execution names the order's permanent id; later another order's does."""
    first = dataclasses.replace(EXECUTION, quantity=4, cumulative_quantity=4)
    desk.ib.open_orders = [dataclasses.replace(RESTING, perm_id=0)]
    desk.settle(BEFORE)
    assert desk.ledger.order(REF).venue_order_id == str(RESTING.order_id)
    desk.ib.open_orders = []
    desk.ib.executions = [dataclasses.replace(first, client_id=RESTING.client_id + 1)]
    desk.settle(BEFORE)
    assert desk.ledger.order(REF).venue_order_id == f'PERM-{EXECUTION.perm_id}'
    other = EXECUTION.perm_id + 1
    desk.ib.executions = [
        dataclasses.replace(
            EXECUTION, execution_id='0000e0d5.6596b4c2.01.01', quantity=6, perm_id=other
        )
    ]
    desk.ib.completed_orders = [done('Filled', 10, perm_id=other)]

    (needs_owner,) = desk.settle(AFTER)

    assert 'more than one permanent id' in needs_owner
    assert [fill.execution_id for fill in desk.ledger.fills(REF)] == [
        first.execution_id
    ]


@pytest.mark.parametrize(
    ('change', 'says'),
    [
        (
            {'open': [RESTING], 'completed': [done('Cancelled', 0, perm_id=900002)]},
            'more than one permanent id',
        ),
        (
            {
                'completed': [done('Filled', 10)],
                'executions': [
                    dataclasses.replace(EXECUTION, perm_id=EXECUTION.perm_id + 1)
                ],
            },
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
    proven: Desk,
):
    """The report of the next day holds the session and no trade of the order."""
    proven.flex.answer = report()

    assert proven.settle(NEXT_DAY) == ()

    assert proven.order == (OrderState.EXPIRED, 0)
    assert proven.settled.clean
    assert proven.settled.notes == ()
    assert proven.settled.closed_batches == (BATCH,)
    assert owing(proven) == []


def test_a_flex_trade_under_the_reference_on_another_day_goes_to_the_owner(
    proven: Desk,
):
    """A trade dated before the order's fill session is not the approved order's fill."""
    early = EXECUTION.at - timedelta(days=3)
    proven.flex.answer = report(trade(at=early, day=early.date()))

    (needs_owner,) = proven.settle(NEXT_DAY)

    assert 'on another day than its fill session' in needs_owner
    assert proven.ledger.fills(REF) == []


def test_a_correction_flex_shows_is_compared_and_not_reported_missing(proven: Desk):
    """The API gave 4 shares, the report corrects their time and adds the other 6."""
    first = dataclasses.replace(EXECUTION, quantity=4, cumulative_quantity=4)
    second = dataclasses.replace(
        EXECUTION, execution_id='0000e0d5.6596b4c2.01.01', quantity=6
    )
    proven.ib.open_orders = [RESTING]
    proven.ib.executions = [first]
    proven.settle(AFTER)
    proven.ib.open_orders, proven.ib.executions = [], []
    proven.ib.positions = {SPY: QUANTITY}
    corrected = trade(
        first,
        at=first.at + timedelta(seconds=1),
        execution_id=f'{first.execution_id[:-1]}2',
    )
    proven.flex.answer = report(corrected, trade(second))

    assert proven.settle(NEXT_DAY) == ()

    assert proven.order == (OrderState.FILLED, QUANTITY)
    assert proven.settled.differences == ()


def test_a_correction_flex_shows_at_another_price_is_a_difference(proven: Desk):
    """The report's revision is compared with the API's, not with itself or left out."""
    first = dataclasses.replace(EXECUTION, quantity=4, cumulative_quantity=4)
    second = dataclasses.replace(
        EXECUTION, execution_id='0000e0d5.6596b4c2.01.01', quantity=6
    )
    proven.ib.open_orders = [RESTING]
    proven.ib.executions = [first]
    proven.settle(AFTER)
    proven.ib.open_orders, proven.ib.executions = [], []
    proven.ib.positions = {SPY: QUANTITY}
    corrected = trade(
        first,
        price=first.price + 1,
        execution_id=f'{first.execution_id[:-1]}2',
    )
    proven.flex.answer = report(corrected, trade(second))

    proven.settle(NEXT_DAY)

    (difference,) = proven.settled.differences
    assert first.execution_id.rpartition('.')[0] in difference
    assert 'differs between the ledger and the Flex report' in difference


def test_a_closed_batch_is_not_compared_with_a_trade_of_another_day(desk: Desk):
    """The trade agrees in all but its day: no proof is made of it, the batch keeps owing."""
    closed_from_the_api(desk)
    early = EXECUTION.at - timedelta(days=3)
    desk.flex.answer = report(trade(at=early, day=early.date()))

    desk.settle(NEXT_DAY)

    assert owing(desk) == [BATCH]
    assert flex_proof(desk.ledger, ACCOUNT) is None
    assert any('on another day' in note for note in desk.settled.notes)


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


def test_flex_dates_change_at_eastern_midnight(desk: Desk):
    """UTC Tuesday still belongs to Monday until New York reaches midnight."""
    midnight = datetime(2026, 12, 8, 5, tzinfo=UTC)
    desk.settle(midnight - timedelta(seconds=1))
    assert desk.flex.asked == 0
    desk.settle(midnight)
    assert desk.flex.period == (date(2026, 12, 1), date(2026, 12, 7))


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


def test_the_last_day_of_the_flex_period_is_still_read(proven: Desk):
    """The period counts back from the day of the run."""
    late = OPENS + timedelta(days=PERIOD_DAYS)
    proven.flex.answer = FlexReport(date(2026, 12, 7), date(2026, 12, 13), late, ())

    assert proven.settle(late) == ()
    assert proven.flex.period == (date(2026, 12, 7), date(2026, 12, 13))

    assert proven.order == (OrderState.EXPIRED, 0)


@pytest.mark.parametrize(
    'reference', ['', REF[:-2], f'{REF}0', REF.upper(), f'{PRIOR}-1']
)
def test_a_flex_trade_under_an_unknown_reference_in_the_instrument_goes_to_the_owner(
    proven: Desk, reference: str
):
    """It could be the order's fill, so the report cannot say the order did not fill.

    Last week's order is in the ledger and in the same instrument, and its
    reference on a trade of this session is as unknown as any other.
    """
    proven.flex.answer = report(trade(order_ref=reference))

    needs = proven.settle(NEXT_DAY)

    assert needs == (
        (
            f'{REF}: the Flex report holds a trade in its instrument on its fill '
            "session under a reference that is none of the ledger's orders for them"
        ),
    )
    assert proven.order == (OrderState.PLANNED, 0)
    assert [fill.origin for fill in proven.ledger.fills(REF)] == []


def test_absence_in_flex_settles_nothing_before_the_query_is_proven(desk: Desk):
    """No report of this account has agreed with the API yet; the owner can resolve."""
    desk.flex.answer = report()

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)
    assert desk.settled.notes == (
        (
            f'the Flex report shows {REF} with 0 of 10 filled; no earlier Flex report '
            'has agreed with the API on a fill of this account, so this one may not '
            'show that shares did not fill'
        ),
    )
    assert flex_proof(desk.ledger, ACCOUNT) is None


def test_a_partial_fill_in_flex_is_stored_and_not_settled_before_the_proof(desk: Desk):
    """The shares found are evidence; that the rest did not fill is not yet believed."""
    desk.flex.answer = report(trade(quantity=4))

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order[0] is OrderState.SUBMIT_UNKNOWN
    assert [fill.quantity for fill in desk.ledger.fills(REF)] == [4]
    assert len(desk.settled.notes) == 1


def test_a_filled_order_flex_does_not_show_is_not_expired_before_the_proof(desk: Desk):
    """IB holds the shares; an empty report must not turn that into a difference."""
    desk.ib.positions = {SPY: QUANTITY}
    desk.flex.answer = report()

    desk.settle(NEXT_DAY)

    assert desk.order == (OrderState.SUBMIT_UNKNOWN, 0)
    assert desk.settled.differences == ()
    assert desk.ledger.open_differences(ACCOUNT) == []


@pytest.mark.parametrize(
    'changes', [{'contract_id': SPY + 1}, {'day': date(2026, 12, 4)}]
)
def test_a_flex_trade_without_a_reference_elsewhere_is_not_the_orders(
    proven: Desk, changes: dict[str, object]
):
    """Another instrument or another session cannot hold this order's fill."""
    proven.flex.answer = report(trade(order_ref='', **changes))

    assert proven.settle(NEXT_DAY) == ()

    assert proven.order == (OrderState.EXPIRED, 0)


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
    assert desk.flex.period == (date(2026, 12, 1), date(2026, 12, 7))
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
    proven: Desk, trades: list[FlexTrade], found: str
):
    """The account is blocked until the owner explains it, and the batch is not compared again."""
    closed_from_the_api(proven)
    proven.flex.answer = report(*trades)

    proven.settle(NEXT_DAY)

    assert proven.settled.differences == (found,)
    assert not proven.settled.clean
    assert owing(proven) == []
    proven.settle(NEXT_DAY)
    assert proven.settled.differences == (found,)
    assert proven.flex.asked == 1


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
    assert desk.settled.notes == (
        (
            '1 closed batches are older than the Flex period and were never compared '
            f'with a Flex report, the oldest {BATCH}'
        ),
    )
    assert desk.settled.clean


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
    proven: Desk, trades: list[FlexTrade], differences: tuple[str, ...]
):
    """An owner resolution stores no fill, so there is no execution to match."""
    proven.settle(AFTER)
    proven.ledger.set_order_state(
        REF,
        OrderUpdate(OrderState.FILLED, QUANTITY, Source.OWNER, note='seen at IB'),
        at=AFTER,
    )
    proven.ib.positions = {SPY: QUANTITY}
    proven.settle(AFTER)
    assert owing(proven) == [BATCH]
    proven.flex.answer = report(*trades)

    proven.settle(NEXT_DAY)

    assert proven.settled.differences == differences
    assert owing(proven) == []


@pytest.mark.parametrize(
    ('listed', 'said'),
    [(done('Filled', 0), QUANTITY), (done('Cancelled', 4), 4)],
)
def test_flex_without_the_shares_ib_lists_does_not_settle_the_order(
    proven: Desk, listed: BrokerOrder, said: int
):
    """IB's completed order says shares filled; a report without them is not believed."""
    proven.ib.completed_orders = [listed]
    proven.flex.answer = report()

    needs = proven.settle(NEXT_DAY)

    assert needs == (
        f'{REF}: IB lists it with {said} filled and the Flex report adds up to 0',
    )
    assert proven.order == (OrderState.PLANNED, 0)


def test_flex_settles_an_order_ib_still_lists_with_the_same_shares(desk: Desk):
    """The completed order and the report agree; the API's executions are gone."""
    desk.ib.completed_orders = [done('Filled', QUANTITY)]
    desk.ib.positions = {SPY: QUANTITY}
    desk.flex.answer = report(trade())

    assert desk.settle(NEXT_DAY) == ()

    assert desk.order == (OrderState.FILLED, QUANTITY)


def test_agreement_with_the_api_is_the_proof_and_later_absence_is_believed(desk: Desk):
    """The comparison that finds an API execution in Flex alike is stored with its time."""
    closed_from_the_api(desk)
    assert flex_proof(desk.ledger, ACCOUNT) is None
    desk.flex.answer = report(trade())

    desk.settle(NEXT_DAY)

    assert flex_proof(desk.ledger, ACCOUNT) == NEXT_DAY
    assert desk.ledger.batch_events(BATCH)[-1].note == (
        'flex: compared, and the API and Flex agree on 1 executions'
    )


@pytest.mark.parametrize('settled_by', ['flex', 'owner'])
def test_a_batch_without_an_api_fill_proves_nothing(desk: Desk, settled_by: str):
    """Flex compared with itself, or with the owner's word, does not prove the query."""
    desk.ib.positions = {SPY: QUANTITY}
    if settled_by == 'owner':
        desk.settle(AFTER)
        update = OrderUpdate(OrderState.FILLED, QUANTITY, Source.OWNER, note='seen')
        desk.ledger.set_order_state(REF, update, at=AFTER)
    desk.flex.answer = report(trade())

    desk.settle(NEXT_DAY)

    assert desk.order == (OrderState.FILLED, QUANTITY)
    assert owing(desk) == []
    assert desk.ledger.batch_events(BATCH)[-1].note == 'flex: compared'
    assert flex_proof(desk.ledger, ACCOUNT) is None


def test_a_run_that_ended_between_opening_and_marking_opens_nothing_twice(proven: Desk):
    """The difference is already open when the batch is compared again."""
    closed_from_the_api(proven)
    found = (
        f'order {REF}: execution 0000e0d5.6596b4c1.01 is in the ledger and not in '
        'the Flex report'
    )
    proven.ledger.open_difference(ACCOUNT, found, at=AFTER)
    proven.flex.answer = report()

    proven.settle(NEXT_DAY)

    assert [d.description for d in proven.ledger.open_differences(ACCOUNT)] == [found]
    assert owing(proven) == []


def test_an_unproven_report_that_lacks_a_fill_blocks_nothing(desk: Desk):
    """Before any report agreed with the API, missing shares are not a difference."""
    closed_from_the_api(desk)
    desk.flex.answer = report()

    desk.settle(NEXT_DAY)

    assert desk.settled.clean
    assert desk.settled.notes == (
        (
            f'batch {BATCH} was not compared with the Flex report: it shows fewer '
            'shares than the ledger counts, and no earlier Flex report has agreed '
            'with the API on a fill of this account, so this one may not show that '
            'shares did not fill'
        ),
    )
    assert owing(desk) == [BATCH]


def test_a_batch_is_not_compared_with_a_report_that_may_misname_its_trades(
    proven: Desk,
):
    """The owner recorded the fill because Flex shows it under an altered reference."""
    proven.settle(AFTER)
    update = OrderUpdate(OrderState.FILLED, QUANTITY, Source.OWNER, note='seen at IB')
    proven.ledger.set_order_state(REF, update, at=AFTER)
    proven.ib.positions = {SPY: QUANTITY}
    proven.flex.answer = report(trade(order_ref=REF[:-2]))

    proven.settle(NEXT_DAY)

    assert proven.settled.clean
    assert proven.settled.notes == (
        (
            f'batch {BATCH} was not compared with the Flex report: it holds a trade in '
            'an instrument of the batch on its fill session under a reference that is '
            "none of the ledger's orders for them"
        ),
    )
    assert owing(proven) == [BATCH]
