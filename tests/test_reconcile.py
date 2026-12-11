"""The reconciliation comparisons of design section 4.1."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.fills import FillConflictError
from quant_trading.ledger import (
    MARKET_ON_OPEN,
    Adjustment,
    AdjustmentSource,
    Fill,
    Ledger,
    NewBatch,
    NewOrder,
    OrderRecord,
    OrderUpdate,
)
from quant_trading.orders import Order, Side
from quant_trading.reconcile import (
    FillDifference,
    PositionDifference,
    cash_is_a_difference,
    fill_differences,
    ledger_positions,
    position_differences,
)
from quant_trading.states import BatchState, OrderState, Source

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
SPY, QQQ = 756733, 320227571
NOW = datetime(2026, 6, 12, 22, 0, tzinfo=UTC)


def order(contract_id: int, side: Side, quantity: int, filled: int) -> OrderRecord:
    """Describe an order row with some shares filled."""
    state = OrderState.FILLED if filled == quantity else OrderState.EXPIRED
    return OrderRecord(
        client_order_id=f'{contract_id}-{side}-{quantity}-{filled}',
        batch_id='b',
        order=Order(contract_id, side, quantity),
        terms=MARKET_ON_OPEN,
        state=state,
        filled_quantity=filled,
        client_id=None,
        venue_order_id=None,
        cancel_requested_at=None,
    )


def adjustment(
    contract_id: int | None, quantity: int | None, kind: str = 'manual trade'
) -> Adjustment:
    """Describe an adjustment event."""
    return Adjustment(
        ACCOUNT, NOW, AdjustmentSource.OWNER, kind, contract_id, quantity, 'statement'
    )


def fill(execution_id: str, **changes: Any) -> Fill:
    """Describe an execution of four shares."""
    facts: dict[str, Any] = {
        'execution_id': execution_id,
        'client_order_id': 'b1-1',
        'contract_id': SPY,
        'quantity': 4,
        'price': Decimal('512.34'),
        'at': NOW,
        'origin': 'api',
    }
    return Fill(**(facts | changes))


# Positions.


def test_buys_add_and_sells_subtract_their_filled_shares():
    """Only what filled counts, not what was ordered."""
    orders = [
        order(SPY, Side.BUY, 10, 10),
        order(SPY, Side.SELL, 4, 4),
        order(QQQ, Side.BUY, 5, 2),
        order(QQQ, Side.BUY, 7, 0),
    ]

    assert ledger_positions(orders, []) == {SPY: 6, QQQ: 2}


def test_adjustment_events_count_in_the_positions():
    """An opening position, a manual sale, and a deposit that moves no shares."""
    adjustments = [
        adjustment(SPY, 12, 'opening position'),
        adjustment(SPY, -2),
        adjustment(None, None, 'deposit'),
    ]

    assert ledger_positions([order(SPY, Side.BUY, 3, 3)], adjustments) == {SPY: 13}
    assert ledger_positions([], adjustments) == {SPY: 10}


def test_an_instrument_that_nets_to_zero_is_not_a_position():
    """Bought and sold again, or adjusted away."""
    orders = [
        order(SPY, Side.BUY, 10, 10),
        order(SPY, Side.SELL, 10, 10),
        order(QQQ, Side.BUY, 1, 1),
    ]

    assert ledger_positions(orders, [adjustment(QQQ, -1)]) == {}


def test_an_order_that_was_never_sent_holds_nothing():
    """Its filled quantity is zero."""
    unsent = OrderRecord(
        'o', 'b', Order(SPY, Side.BUY, 10), MARKET_ON_OPEN, None, 0, None, None, None
    )

    assert ledger_positions([unsent], []) == {}


def test_a_short_position_shows_as_negative():
    """The MVP never sells short; if the ledger implies it, reconciliation must see it."""
    assert ledger_positions([order(SPY, Side.SELL, 3, 3)], []) == {SPY: -3}


def test_positions_agree_with_a_real_ledger(tmp_path: Path):
    """The ledger's own listings feed the comparison."""
    ledger = Ledger.create(tmp_path / 'ledger.sqlite')
    ledger.record_adjustment(adjustment(QQQ, 5, 'opening position'))
    ledger.create_batch(
        NewBatch(
            batch_id='b1',
            account=ACCOUNT,
            manual=False,
            evaluation_day=date(2026, 6, 12),
            fill_session=date(2026, 6, 15),
            cutoff=datetime(2026, 6, 15, 13, 28, tzinfo=UTC),
            capital=Decimal(5000),
            snapshot='snapshot-1',
            targets=(),
            orders=(
                NewOrder('b1-1', Order(SPY, Side.BUY, 10), MARKET_ON_OPEN),
                NewOrder('b1-2', Order(QQQ, Side.SELL, 5), MARKET_ON_OPEN),
            ),
        ),
        at=NOW,
    )
    ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)
    ledger.plan_orders('b1', at=NOW)
    ledger.set_order_state(
        'b1-1', OrderUpdate(OrderState.FILLED, 10, Source.IB_RECORD), at=NOW
    )
    ledger.set_order_state(
        'b1-2', OrderUpdate(OrderState.EXPIRED, 3, Source.IB_RECORD), at=NOW
    )

    positions = ledger_positions(
        ledger.account_orders(ACCOUNT), ledger.adjustments(ACCOUNT)
    )

    assert positions == {SPY: 10, QQQ: 2}
    assert [r.client_order_id for r in ledger.account_orders(ACCOUNT)] == [
        'b1-1',
        'b1-2',
    ]
    assert ledger.account_orders('DU0000002') == []
    ledger.close()


def test_positions_that_agree_show_no_difference():
    """Zero shares and no entry are the same thing."""
    assert position_differences({SPY: 10}, {SPY: 10}) == []
    assert position_differences({SPY: 10, QQQ: 0}, {SPY: 10}) == []
    assert position_differences({}, {QQQ: 0}) == []
    assert position_differences({}, {}) == []


def test_every_disagreement_is_listed_by_contract_id():
    """More at IB, fewer at IB, only at IB, only in the ledger."""
    ledger = {SPY: 10, QQQ: 5, 3: 1}
    ib = {SPY: 13, QQQ: 4, 7: 2}

    assert position_differences(ledger, ib) == [
        PositionDifference(3, 1, 0),
        PositionDifference(7, 0, 2),
        PositionDifference(SPY, 10, 13),
        PositionDifference(QQQ, 5, 4),
    ]


@pytest.mark.parametrize(
    'state',
    [
        OrderState.PLANNED,
        OrderState.SUBMITTED,
        OrderState.PARTIALLY_FILLED,
        OrderState.SUBMIT_UNKNOWN,
    ],
)
def test_positions_are_not_derived_while_an_order_is_unfinished(state: OrderState):
    """Its row may lag IB, and a difference explained now would be wrong later."""
    working = OrderRecord(
        'o', 'b', Order(SPY, Side.BUY, 10), MARKET_ON_OPEN, state, 0, None, None, None
    )

    with pytest.raises(ValueError, match=f'order o is {state}'):
        ledger_positions([order(SPY, Side.BUY, 3, 3), working], [])


@pytest.mark.parametrize(
    'bad',
    [
        {SPY: 10.0},
        {SPY: True},
        {SPY: Decimal(10)},
        {SPY: None},
        {'756733': 10},
        {756733.0: 10},
    ],
)
def test_positions_must_be_whole_shares_by_whole_contract_id(bad: Any):
    """IB reports floats; 10.0 must not pass as 10 unnoticed, and 10.5 must not pass at all."""
    with pytest.raises(TypeError, match='IB positions must map'):
        position_differences({SPY: 10}, bad)
    with pytest.raises(TypeError, match='ledger positions must map'):
        position_differences(bad, {SPY: 10})


# Cash.


@pytest.mark.parametrize(
    ('cash', 'difference'),
    [
        (Decimal('-0.01'), True),
        (Decimal(0), False),
        (Decimal('-0'), False),
        (Decimal('12.5'), False),
    ],
)
def test_only_negative_cash_is_a_difference(cash: Decimal, *, difference: bool):
    """Cash is not reconciled otherwise."""
    assert cash_is_a_difference(cash) is difference


@pytest.mark.parametrize(
    'bad', [-1, -1.0, None, Decimal('NaN'), Decimal('-Infinity'), '-5']
)
def test_cash_must_be_a_finite_decimal(bad: Any):
    """A failed read is not 'no difference'."""
    with pytest.raises(TypeError, match='cash must be a finite Decimal'):
        cash_is_a_difference(bad)


# Fills against the Flex query.


def test_fills_that_flex_confirms_show_no_difference():
    """Same executions, same shares, same prices; the source and a trailing zero do not matter."""
    ledger = [fill('a.01'), fill('b.01', quantity=6)]
    flex = [
        fill('b.01', quantity=6, origin='flex'),
        fill('a.01', price=Decimal('512.340'), origin='flex'),
    ]

    assert fill_differences(ledger, flex) == []
    assert fill_differences([], []) == []


def test_a_fill_that_only_one_side_shows_is_a_difference():
    """Missing in Flex, and unknown to the ledger."""
    ours, theirs = fill('a.01'), fill('c.01', quantity=9)

    assert fill_differences([ours, fill('b.01')], [fill('b.01'), theirs]) == [
        FillDifference('a', ours, None),
        FillDifference('c', None, theirs),
    ]


@pytest.mark.parametrize(
    'changes',
    [
        {'quantity': 5},
        {'price': Decimal('512.35')},
        {'price': Decimal('512.3401')},
        {'contract_id': QQQ},
        {'client_order_id': 'b1-2'},
    ],
)
def test_a_fill_that_differs_in_order_contract_shares_or_price_is_a_difference(
    changes: dict[str, Any],
):
    """Prices are compared exactly, also below a cent. Time and source are not compared."""
    ours, theirs = fill('a.01'), fill('a.01', **changes)

    assert fill_differences([ours], [theirs]) == [FillDifference('a', ours, theirs)]
    assert (
        fill_differences([ours], [fill('a.01', at=NOW.replace(hour=23), origin='flex')])
        == []
    )


def test_a_correction_that_only_flex_shows_is_compared_with_what_it_corrects():
    """The ledger closed the batch on the first revision; Flex later shows a corrected price."""
    ours, corrected = fill('a.01'), fill('a.02', price=Decimal('512.30'))

    assert fill_differences([ours], [fill('a.01'), corrected]) == [
        FillDifference('a', ours, corrected)
    ]


def test_passing_fills_that_came_from_flex_hides_the_difference():
    """Why the caller must pass only what came from the API."""
    ours, corrected = fill('a.01'), fill('a.02', price=Decimal('512.30'), origin='flex')

    assert fill_differences([ours, corrected], [corrected]) == []
    assert fill_differences([ours], [corrected]) == [
        FillDifference('a', ours, corrected)
    ]


def test_contradictory_fills_stop_the_comparison():
    """They go to owner resolution first."""
    with pytest.raises(FillConflictError):
        fill_differences([fill('a.01')], [fill('b.01'), fill('b.01', quantity=1)])
