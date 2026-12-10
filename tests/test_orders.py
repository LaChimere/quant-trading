"""The order formula and the pre-trade checks of design sections 3 and 4.2."""

from decimal import Decimal
from typing import Any

import pytest

from quant_trading.orders import (
    BlockedOrder,
    Limits,
    Order,
    OrderPlan,
    Side,
    plan_orders,
)

# Invented contract ids and prices.
AAA = 101
BBB = 102
CCC = 103
OFF_LIST = 999
PRICES = {AAA: Decimal(50), BBB: Decimal(20), CCC: Decimal(10)}


def limits(**changes: Any) -> Limits:
    """Build roomy limits, changed as a test needs."""
    values: dict[str, Any] = {
        'instruments': frozenset({AAA, BBB, CCC}),
        'per_order_cap': Decimal(10_000),
        'precautionary_limit': Decimal(20_000),
        'max_orders': 5,
        'minimum_trade_value': Decimal(100),
        'cash_buffer_rate': Decimal('0.005'),
        'manual_buy_cap': Decimal(500),
    }
    values.update(changes)
    return Limits(**values)


def plan(
    targets: dict[int, int],
    positions: dict[int, int] | None = None,
    *,
    open_orders: dict[int, int] | None = None,
    cash: Decimal = Decimal(100_000),
    using: Limits | None = None,
    manual: bool = False,
) -> OrderPlan:
    """Plan a batch with plenty of cash and roomy limits unless told otherwise."""
    return plan_orders(
        targets=targets,
        positions=positions or {},
        open_orders=open_orders or {},
        prices=PRICES,
        cash=cash,
        limits=using or limits(),
        manual=manual,
    )


def reasons(result: OrderPlan, contract_id: int) -> tuple[str, ...]:
    """Return why the order for one instrument was blocked."""
    (blocked,) = [b for b in result.blocked if b.order.contract_id == contract_id]
    return blocked.reasons


def test_a_buy_is_the_target_minus_the_position():
    """Orders = target positions - (current positions + open orders)."""
    result = plan({AAA: 100}, {AAA: 40})

    assert result.orders == (Order(AAA, Side.BUY, 60),)
    assert result.blocked == ()


def test_a_sell_is_the_position_minus_the_target():
    """A lower target sells the difference."""
    result = plan({AAA: 40}, {AAA: 100})

    assert result.orders == (Order(AAA, Side.SELL, 60),)


def test_a_position_at_its_target_needs_no_order():
    """Most evaluations change nothing."""
    result = plan({AAA: 100, BBB: 0}, {AAA: 100})

    assert result == OrderPlan((), (), Decimal(100_000))


def test_a_working_buy_counts_towards_the_target():
    """An open order is not ordered again."""
    result = plan({AAA: 100}, {AAA: 40}, open_orders={AAA: 25})

    assert result.orders == (Order(AAA, Side.BUY, 35),)


def test_a_working_sell_counts_towards_the_target():
    """Thirty shares are already on their way out."""
    result = plan({AAA: 0}, {AAA: 100}, open_orders={AAA: -30})

    assert result.orders == (Order(AAA, Side.SELL, 70),)


def test_an_open_order_that_already_reaches_the_target_needs_no_order():
    """The formula nets to zero."""
    result = plan({AAA: 100}, {AAA: 40}, open_orders={AAA: 60})

    assert result.orders == ()


def test_sells_come_before_buys():
    """Send order: sells first, each side by contract id."""
    result = plan({AAA: 10, BBB: 0, CCC: 0}, {BBB: 50, CCC: 60})

    assert result.orders == (
        Order(BBB, Side.SELL, 50),
        Order(CCC, Side.SELL, 60),
        Order(AAA, Side.BUY, 10),
    )


def test_projected_cash_adds_sells_and_subtracts_buys():
    """Cash after the batch, at the prices used for share counts."""
    result = plan({AAA: 10, BBB: 0}, {BBB: 50}, cash=Decimal(1_000))

    assert result.projected_cash == Decimal(1_000) + 50 * 20 - 10 * 50


def test_an_instrument_off_the_list_is_blocked():
    """The instrument is on the program's list."""
    prices = {**PRICES, OFF_LIST: Decimal(10)}

    result = plan_orders(
        targets={OFF_LIST: 20},
        positions={},
        open_orders={},
        prices=prices,
        cash=Decimal(100_000),
        limits=limits(),
    )

    assert result.orders == ()
    assert result.blocked == (
        BlockedOrder(
            Order(OFF_LIST, Side.BUY, 20), ("instrument is not on the program's list",)
        ),
    )


def test_a_negative_target_is_blocked():
    """Every target is zero or more."""
    result = plan({AAA: -5}, {AAA: 10})

    assert result.orders == ()
    assert any('negative' in reason for reason in reasons(result, AAA))


def test_a_sell_larger_than_the_position_is_blocked():
    """The program never sells short: a working buy is not a position yet."""
    result = plan({AAA: 0}, {AAA: 100}, open_orders={AAA: 50})

    assert result.orders == ()
    assert reasons(result, AAA) == ('sell of 150 is larger than the position of 100',)


def test_a_buy_at_the_per_order_cap_passes_and_one_above_it_is_blocked():
    """Order value is within the per-order cap."""
    cap = limits(per_order_cap=Decimal(5_000))

    assert plan({AAA: 100}, using=cap).orders == (Order(AAA, Side.BUY, 100),)
    assert plan({AAA: 101}, using=cap).orders == ()
    assert 'per-order cap' in reasons(plan({AAA: 101}, using=cap), AAA)[0]


def test_a_partial_sell_is_held_to_the_per_order_cap():
    """The cap is for buys and partial sells."""
    cap = limits(per_order_cap=Decimal(5_000))

    result = plan({AAA: 10}, {AAA: 200}, using=cap)

    assert result.orders == ()
    assert 'per-order cap' in reasons(result, AAA)[0]


def test_a_full_exit_may_exceed_the_per_order_cap():
    """Except a sell that takes a position to zero."""
    cap = limits(per_order_cap=Decimal(5_000))

    result = plan({AAA: 0}, {AAA: 200}, using=cap)

    assert result.orders == (Order(AAA, Side.SELL, 200),)


def test_a_full_exit_above_the_precautionary_limit_is_blocked():
    """IBKR's limit is the outer limit for every order, full exits included."""
    result = plan({AAA: 0}, {AAA: 500})

    assert result.orders == ()
    assert 'precautionary limit' in reasons(result, AAA)[0]


def test_an_order_at_the_minimum_passes_and_one_below_it_is_blocked():
    """The order is at least the minimum trade size."""
    assert plan({BBB: 5}).orders == (Order(BBB, Side.BUY, 5),)
    assert plan({BBB: 4}).orders == ()
    assert 'minimum trade value' in reasons(plan({BBB: 4}), BBB)[0]


def test_a_small_partial_sell_is_blocked():
    """The minimum is for partial sells too."""
    result = plan({BBB: 98}, {BBB: 100})

    assert result.orders == ()
    assert 'minimum trade value' in reasons(result, BBB)[0]


def test_a_small_full_exit_passes():
    """Except a sell that takes a position to zero: the last shares can always go."""
    result = plan({BBB: 0}, {BBB: 2})

    assert result.orders == (Order(BBB, Side.SELL, 2),)


def test_the_rest_of_a_full_exit_passes_while_part_of_it_is_already_working():
    """With the working sell it takes the position to zero."""
    result = plan({BBB: 0}, {BBB: 100}, open_orders={BBB: -98})

    assert result.orders == (Order(BBB, Side.SELL, 2),)


def test_an_order_can_fail_several_checks_at_once():
    """Every failed check is listed."""
    result = plan(
        {AAA: 300},
        using=limits(per_order_cap=Decimal(5_000), precautionary_limit=Decimal(6_000)),
    )

    assert len(reasons(result, AAA)) == 2


def test_a_batch_with_more_orders_than_the_cap_sends_nothing():
    """The order count is within its cap; no part of such a batch is trusted."""
    result = plan({AAA: 10, BBB: 10, CCC: 20}, using=limits(max_orders=2))

    assert result.orders == ()
    assert len(result.blocked) == 3
    assert all('more than the cap of 2' in b.reasons[0] for b in result.blocked)
    assert result.projected_cash == Decimal(100_000)


def test_blocked_orders_do_not_count_towards_the_order_cap():
    """Only orders that would be sent are counted."""
    result = plan({AAA: 10, BBB: 10, CCC: 1}, using=limits(max_orders=2))

    assert result.orders == (Order(AAA, Side.BUY, 10), Order(BBB, Side.BUY, 10))
    assert [b.order.contract_id for b in result.blocked] == [CCC]


def test_buys_that_cash_does_not_cover_are_blocked():
    """Projected cash after the batch, with a cash buffer, is not negative."""
    result = plan({AAA: 20}, cash=Decimal(999))

    assert result.orders == ()
    assert 'projected cash' in reasons(result, AAA)[0]
    assert result.projected_cash == Decimal(999)


def test_the_cash_buffer_is_a_share_of_the_buy_value():
    """A buy of 1,000 with a buffer of 0.5% needs 1,005."""
    assert plan({AAA: 20}, cash=Decimal(1_005)).orders == (Order(AAA, Side.BUY, 20),)
    assert plan({AAA: 20}, cash=Decimal('1004.99')).orders == ()


def test_a_sell_pays_for_a_buy_in_the_same_batch():
    """The proceeds of the sell count as cash."""
    result = plan({AAA: 20, BBB: 0}, {BBB: 60}, cash=Decimal(0))

    assert result.orders == (Order(BBB, Side.SELL, 60), Order(AAA, Side.BUY, 20))
    assert result.projected_cash == Decimal(200)


def test_when_cash_falls_short_the_sells_still_go():
    """A failing order is left out; the others are sent."""
    result = plan({AAA: 100, BBB: 0}, {BBB: 60}, cash=Decimal(0))

    assert result.orders == (Order(BBB, Side.SELL, 60),)
    assert [b.order for b in result.blocked] == [Order(AAA, Side.BUY, 100)]
    assert result.projected_cash == Decimal(1_200)


def test_projected_cash_leaves_out_blocked_orders():
    """The projected cash is computed without the blocked orders."""
    result = plan({AAA: 300, BBB: 10}, cash=Decimal(1_000))

    assert result.orders == (Order(BBB, Side.BUY, 10),)
    assert result.projected_cash == Decimal(800)


def test_a_manual_buy_is_held_to_the_manual_cap():
    """A hand-set target buys little."""
    assert plan({AAA: 10}, manual=True).orders == (Order(AAA, Side.BUY, 10),)
    assert plan({AAA: 11}, manual=True).orders == ()
    assert 'cap of 500' in reasons(plan({AAA: 11}, manual=True), AAA)[0]


def test_a_manual_buy_must_meet_the_minimum():
    """Its buys must meet the minimum trade size."""
    assert plan({AAA: 1}, manual=True).orders == ()


def test_a_manual_sell_is_not_held_to_the_manual_cap():
    """Its sells are not held to that low cap."""
    result = plan({AAA: 100}, {AAA: 150}, manual=True)

    assert result.orders == (Order(AAA, Side.SELL, 50),)


def test_a_held_instrument_without_a_target_is_an_error():
    """A missing target must not sell a position by accident."""
    with pytest.raises(ValueError, match=f'no target for instrument {BBB}'):
        plan({AAA: 10}, {BBB: 50})


def test_an_instrument_on_order_without_a_target_is_an_error():
    """The same for an order still working."""
    with pytest.raises(ValueError, match=f'no target for instrument {BBB}'):
        plan({AAA: 10}, open_orders={BBB: 5})


def test_an_empty_position_needs_no_target():
    """IB may list an instrument with nothing in it."""
    assert plan({AAA: 10}, {BBB: 0}).orders == (Order(AAA, Side.BUY, 10),)


def test_a_short_position_is_an_error():
    """The program never holds one; reconciliation stops before this."""
    with pytest.raises(ValueError, match='position'):
        plan({AAA: 0}, {AAA: -10})


def test_working_sells_for_more_than_is_held_are_an_error():
    """The account is heading short; no plan is made on top of that."""
    with pytest.raises(ValueError, match='working sells of 30'):
        plan({AAA: 0}, {AAA: 20}, open_orders={AAA: -30})
    with pytest.raises(ValueError, match='working sells of 30'):
        plan({AAA: 0}, open_orders={AAA: -30})


def test_working_sells_for_exactly_what_is_held_are_fine():
    """The exit is already on its way."""
    assert plan({AAA: 0}, {AAA: 30}, open_orders={AAA: -30}).orders == ()


def test_an_order_without_a_price_is_an_error():
    """A missing price is a data failure, not a blocked order."""
    with pytest.raises(ValueError, match='no price'):
        plan_orders(
            targets={AAA: 10},
            positions={},
            open_orders={},
            prices={},
            cash=Decimal(1_000),
            limits=limits(),
        )


def test_an_instrument_that_needs_no_order_needs_no_price():
    """Only orders are valued."""
    result = plan_orders(
        targets={AAA: 10},
        positions={AAA: 10},
        open_orders={},
        prices={},
        cash=Decimal(1_000),
        limits=limits(),
    )

    assert result.orders == ()


@pytest.mark.parametrize(
    'bad', [Decimal(0), Decimal(-1), Decimal('NaN'), Decimal('Infinity')]
)
def test_a_price_must_be_positive_and_finite(bad: Decimal):
    """A NaN price would pass every comparison."""
    with pytest.raises(ValueError, match='price'):
        plan_orders(
            targets={AAA: 10},
            positions={},
            open_orders={},
            prices={AAA: bad},
            cash=Decimal(1_000),
            limits=limits(),
        )


@pytest.mark.parametrize('bad', [50.0, 50, '50', None])
def test_a_price_must_be_a_decimal(bad: Any):
    """IB reports prices as floats; they are converted before planning."""
    with pytest.raises(TypeError, match='price'):
        plan_orders(
            targets={AAA: 10},
            positions={},
            open_orders={},
            prices={AAA: bad},
            cash=Decimal(1_000),
            limits=limits(),
        )


@pytest.mark.parametrize(
    'bad', [1000.0, 1000, None, Decimal('NaN'), Decimal('-Infinity')]
)
def test_cash_must_be_a_finite_decimal(bad: Any):
    """Cash is read from IB and may be negative, but it is a number."""
    with pytest.raises(TypeError, match='cash'):
        plan({AAA: 10}, cash=bad)


def test_negative_cash_blocks_buys_and_lets_sells_through():
    """A debit after an opening gap is paid down, not added to."""
    result = plan({AAA: 10, BBB: 0}, {BBB: 10}, cash=Decimal(-50))

    assert result.orders == (Order(BBB, Side.SELL, 10),)


@pytest.mark.parametrize('bad', [10.0, True, '10', None])
@pytest.mark.parametrize('book', ['targets', 'positions', 'open_orders'])
def test_share_counts_must_be_whole_numbers(book: str, bad: Any):
    """IB reports share counts as floats; they are converted before planning."""
    books: dict[str, Any] = {
        'targets': {AAA: 10},
        'positions': {AAA: 5},
        'open_orders': {AAA: 1},
    }
    books[book] = {AAA: bad}

    with pytest.raises(TypeError, match='whole number'):
        plan_orders(prices=PRICES, cash=Decimal(1_000), limits=limits(), **books)


@pytest.mark.parametrize('bad', [None, 0, 1, 'yes'])
def test_manual_must_be_true_or_false(bad: Any):
    """A truthy value must not switch the caps."""
    with pytest.raises(TypeError, match='manual'):
        plan({AAA: 10}, manual=bad)


def test_the_per_order_cap_may_not_exceed_the_precautionary_limit():
    """IBKR's limit is the outer one."""
    with pytest.raises(ValueError, match='per_order_cap'):
        limits(per_order_cap=Decimal(30_000))


def test_the_manual_cap_may_not_exceed_the_per_order_cap():
    """It is a separate low cap."""
    with pytest.raises(ValueError, match='manual_buy_cap'):
        limits(manual_buy_cap=Decimal(10_001))


@pytest.mark.parametrize(
    'name',
    [
        'per_order_cap',
        'precautionary_limit',
        'minimum_trade_value',
        'cash_buffer_rate',
        'manual_buy_cap',
    ],
)
@pytest.mark.parametrize('bad', [Decimal(-1), Decimal('NaN'), 100.0, 100, None])
def test_a_limit_must_be_a_finite_decimal_of_zero_or_more(name: str, bad: Any):
    """A limit that is not a number limits nothing."""
    with pytest.raises((TypeError, ValueError), match=name):
        limits(**{name: bad})


@pytest.mark.parametrize('bad', [0, -1, 2.0, True, None])
def test_the_order_cap_must_be_a_whole_number_of_at_least_one(bad: Any):
    """Zero orders is not a cap; it is a switch."""
    with pytest.raises((TypeError, ValueError), match='max_orders'):
        limits(max_orders=bad)
