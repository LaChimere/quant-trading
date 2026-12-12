"""Step a of a run: what IB's records make of an unfinished order (design 4.1, 4.7)."""

import dataclasses
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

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
    TimeInForce,
)
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run.settle import Settled, settle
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
        self.settled = settle(self.ledger, ACCOUNT, broker, now)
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
