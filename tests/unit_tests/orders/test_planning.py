"""The order formula and the pre-trade checks of design sections 3 and 4.2."""

import decimal
import random
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from quant_trading.common.checks import MAX_AMOUNT, MAX_CONTRACT_ID, MAX_SHARES
from quant_trading.orders.planning import (
    Limits,
    Order,
    OrderPlan,
    PlannedOrder,
    PlanningStopError,
    Side,
    plan_orders,
)

# Invented contract ids and prices.
AAA = 101
BBB = 102
CCC = 103
OFF_LIST = 999
PRICES = {AAA: Decimal(50), BBB: Decimal(20), CCC: Decimal(10)}
RATE = Decimal('0.005')
ON_BOTH_LEGS = 'with a buffer of 0.005 on the sells that fund the buys and on the buys'


def limits(**changes: Any) -> Limits:
    """Build roomy limits, changed as a test needs."""
    values: dict[str, Any] = {
        'instruments': frozenset({AAA, BBB, CCC}),
        'per_order_cap': Decimal(10_000),
        'precautionary_limit': Decimal(20_000),
        'max_orders': 5,
        'minimum_trade_value': Decimal(100),
        'cash_buffer_rate': RATE,
        'manual_buy_cap': Decimal(500),
    }
    values.update(changes)
    return Limits(**values)


def plan(
    targets: Any,
    positions: Any = None,
    *,
    working_buys: Any = None,
    working_sells: Any = None,
    prices: Any = None,
    cash: Any = Decimal(100_000),
    using: Any = None,
    manual: Any = False,
) -> OrderPlan:
    """Plan a batch with plenty of cash and roomy limits unless told otherwise."""
    return plan_orders(
        targets=targets,
        positions={} if positions is None else positions,
        working_buys={} if working_buys is None else working_buys,
        working_sells={} if working_sells is None else working_sells,
        prices=PRICES if prices is None else prices,
        cash=cash,
        limits=limits() if using is None else using,
        manual=manual,
    )


def sent(result: OrderPlan) -> list[Order]:
    """Return the orders the batch would send."""
    return [planned.order for planned in result.orders]


def left_out(result: OrderPlan) -> list[Order]:
    """Return the orders the batch leaves out."""
    return [planned.order for planned in result.blocked]


def reasons(result: OrderPlan, contract_id: int) -> tuple[str, ...]:
    """Return why the order for one instrument was blocked."""
    (blocked,) = [b for b in result.blocked if b.order.contract_id == contract_id]
    return blocked.reasons


# The formula


def test_a_buy_is_the_target_minus_the_position():
    """Orders = target positions - (current positions + open orders)."""
    result = plan({AAA: 100}, {AAA: 40})

    assert sent(result) == [Order(AAA, Side.BUY, 60)]
    assert result.blocked == ()


def test_a_sell_is_the_position_minus_the_target():
    """A lower target sells the difference."""
    assert sent(plan({AAA: 40}, {AAA: 100})) == [Order(AAA, Side.SELL, 60)]


def test_a_position_at_its_target_needs_no_order():
    """Most evaluations change nothing."""
    result = plan({AAA: 100, BBB: 0}, {AAA: 100})

    assert result == OrderPlan((), (), Decimal(100_000), Decimal(0))


def test_a_working_buy_counts_towards_the_target():
    """An open order is not ordered again."""
    result = plan({AAA: 100}, {AAA: 40}, working_buys={AAA: 25})

    assert sent(result) == [Order(AAA, Side.BUY, 35)]


def test_a_working_sell_counts_towards_the_target():
    """Thirty shares are already on their way out."""
    result = plan({AAA: 0}, {AAA: 100}, working_sells={AAA: 30})

    assert sent(result) == [Order(AAA, Side.SELL, 70)]


def test_working_orders_on_both_sides_are_netted_in_the_formula():
    """Target 80 from 100 held, 20 on order to buy and 30 to sell: 10 more to sell."""
    result = plan(
        {AAA: 80}, {AAA: 100}, working_buys={AAA: 20}, working_sells={AAA: 30}
    )

    assert sent(result) == [Order(AAA, Side.SELL, 10)]


def test_a_working_order_that_already_reaches_the_target_needs_no_order():
    """The formula nets to zero."""
    assert sent(plan({AAA: 100}, {AAA: 40}, working_buys={AAA: 60})) == []


def test_sells_come_before_buys_each_side_by_contract_id():
    """Send order: sells first. The order of the inputs does not matter."""
    result = plan({CCC: 0, AAA: 10, BBB: 0}, {CCC: 60, BBB: 50})

    assert sent(result) == [
        Order(BBB, Side.SELL, 50),
        Order(CCC, Side.SELL, 60),
        Order(AAA, Side.BUY, 10),
    ]


def test_blocked_orders_are_listed_by_contract_id():
    """The report reads the same on every run."""
    result = plan({CCC: 1, AAA: 1, BBB: 1})

    assert [b.order.contract_id for b in result.blocked] == [AAA, BBB, CCC]


def test_a_planned_order_carries_the_figures_it_was_checked_on():
    """The owner approves from these, and the node's limit needs the exit's value."""
    result = plan({AAA: 0}, {AAA: 100}, working_sells={AAA: 30})

    assert result.orders == (
        PlannedOrder(
            order=Order(AAA, Side.SELL, 70),
            price=Decimal(50),
            value=Decimal(3_500),
            full_exit=True,
            target=0,
            position=100,
            working_buys=0,
            working_sells=30,
            reasons=(),
        ),
    )


def test_a_partial_sell_and_a_buy_are_not_full_exits():
    """Only a sell to a target of zero is one."""
    result = plan({AAA: 10, BBB: 30}, {AAA: 20})

    assert [planned.full_exit for planned in result.orders] == [False, False]


# Per-order checks


def test_an_instrument_off_the_list_is_blocked():
    """The instrument is on the program's list."""
    result = plan({OFF_LIST: 20}, prices={OFF_LIST: Decimal(10)})

    assert sent(result) == []
    assert reasons(result, OFF_LIST) == ("instrument is not on the program's list",)


def test_a_full_exit_from_an_instrument_off_the_list_is_blocked():
    """The list applies to sells too; the owner sells it in IBKR's apps."""
    result = plan({OFF_LIST: 0}, {OFF_LIST: 20}, prices={OFF_LIST: Decimal(10)})

    assert sent(result) == []
    assert reasons(result, OFF_LIST) == ("instrument is not on the program's list",)


def test_a_negative_target_is_blocked():
    """Every target is zero or more. Such an order would also sell more than is held."""
    result = plan({AAA: -5}, {AAA: 100}, working_sells={AAA: 10})

    assert left_out(result) == [Order(AAA, Side.SELL, 95)]
    assert reasons(result, AAA) == (
        'target of -5 is negative',
        'sell of 95 plus working sells of 10 is more than the position of 100',
    )


def test_a_sell_larger_than_the_position_is_blocked():
    """The program never sells short: a working buy is not a position yet."""
    result = plan({AAA: 0}, {AAA: 100}, working_buys={AAA: 50})

    assert sent(result) == []
    assert reasons(result, AAA) == (
        (
            'sell of 150 plus working sells of 0 is more than the position of 100'
            '; 50 on order to buy are not held yet'
        ),
    )


def test_a_sell_that_with_working_sells_exceeds_the_position_is_blocked():
    """If the working buy does not fill, 30 + 90 would leave the account short."""
    result = plan({AAA: 0}, {AAA: 100}, working_buys={AAA: 20}, working_sells={AAA: 30})

    assert sent(result) == []
    assert reasons(result, AAA) == (
        (
            'sell of 90 plus working sells of 30 is more than the position of 100'
            '; 20 on order to buy are not held yet'
        ),
    )


def test_a_buy_must_be_under_the_per_order_cap():
    """Order value is under the per-order cap: a value equal to it is not."""
    cap = limits(per_order_cap=Decimal(5_000))

    assert sent(plan({AAA: 99}, using=cap)) == [Order(AAA, Side.BUY, 99)]
    assert reasons(plan({AAA: 100}, using=cap), AAA) == (
        'value 5000 is not under the per-order cap of 5000',
    )
    assert sent(plan({AAA: 101}, using=cap)) == []


def test_a_partial_sell_is_held_to_the_per_order_cap():
    """The cap is for buys and partial sells."""
    result = plan({AAA: 10}, {AAA: 200}, using=limits(per_order_cap=Decimal(5_000)))

    assert sent(result) == []
    assert reasons(result, AAA) == (
        'value 9500 is not under the per-order cap of 5000',
    )


def test_a_full_exit_may_exceed_the_per_order_cap():
    """Except a sell that takes a position to zero."""
    result = plan({AAA: 0}, {AAA: 200}, using=limits(per_order_cap=Decimal(5_000)))

    assert sent(result) == [Order(AAA, Side.SELL, 200)]


def test_a_full_exit_worth_more_than_the_precautionary_limit_is_blocked():
    """IBKR's limit is the outer limit for every order, full exits included."""
    assert sent(plan({AAA: 0}, {AAA: 400})) == [Order(AAA, Side.SELL, 400)]
    assert reasons(plan({AAA: 0}, {AAA: 401}), AAA) == (
        "value 20050 is more than IBKR's precautionary limit of 20000",
    )


def test_an_order_must_be_worth_at_least_the_minimum():
    """The order is at least the minimum trade size."""
    assert sent(plan({BBB: 5})) == [Order(BBB, Side.BUY, 5)]
    assert reasons(plan({BBB: 4}), BBB) == (
        'value 80 is below the minimum trade value of 100',
    )


def test_a_small_partial_sell_is_blocked():
    """The minimum is for partial sells too."""
    result = plan({BBB: 98}, {BBB: 100})

    assert reasons(result, BBB) == ('value 40 is below the minimum trade value of 100',)


def test_a_small_full_exit_passes():
    """Except a sell that takes a position to zero: the last shares can always go."""
    assert sent(plan({BBB: 0}, {BBB: 2})) == [Order(BBB, Side.SELL, 2)]


def test_the_rest_of_a_full_exit_passes_while_part_of_it_is_already_working():
    """With the working sell it takes the position to zero."""
    result = plan({BBB: 0}, {BBB: 100}, working_sells={BBB: 98})

    assert sent(result) == [Order(BBB, Side.SELL, 2)]


def test_every_failed_check_is_listed():
    """An order can fail several checks at once."""
    result = plan({OFF_LIST: 3_000}, prices={OFF_LIST: Decimal(10)})

    assert reasons(result, OFF_LIST) == (
        "instrument is not on the program's list",
        "value 30000 is more than IBKR's precautionary limit of 20000",
        'value 30000 is not under the per-order cap of 10000',
    )


def test_a_manual_buy_must_be_under_the_manual_cap():
    """A hand-set target buys little, and the reason names the cap that applied."""
    assert sent(plan({AAA: 9}, manual=True)) == [Order(AAA, Side.BUY, 9)]
    assert reasons(plan({AAA: 10}, manual=True), AAA) == (
        'value 500 is not under the manual buy cap of 500',
    )


def test_a_manual_buy_must_meet_the_minimum():
    """Its buys must meet the minimum trade size."""
    assert sent(plan({AAA: 1}, manual=True)) == []


def test_a_manual_sell_is_held_to_the_per_order_cap_not_the_manual_cap():
    """Its sells are not held to that low cap."""
    assert sent(plan({AAA: 100}, {AAA: 150}, manual=True)) == [
        Order(AAA, Side.SELL, 50)
    ]
    assert sent(plan({AAA: 0}, {AAA: 150}, manual=True)) == [Order(AAA, Side.SELL, 150)]
    assert sent(plan({AAA: 100}, {AAA: 300}, manual=True)) == []


# Cash


def test_cash_must_cover_a_buy_with_the_buffer():
    """A buy of 1,000 with a buffer of 0.5% needs 1,005."""
    assert sent(plan({AAA: 20}, cash=Decimal(1_005))) == [Order(AAA, Side.BUY, 20)]

    short = plan({AAA: 20}, cash=Decimal('1004.99'))

    assert sent(short) == []
    assert reasons(short, AAA) == (f'cash would be short by 0.010 {ON_BOTH_LEGS}',)
    assert short.projected_cash == Decimal('1004.99')


def test_a_buy_sized_from_all_the_cash_is_blocked_when_too_little_is_left_over():
    """222 shares at 450.37 leave 17.86 of 100,000; the buffer needs 499.91."""
    price = {AAA: Decimal('450.37')}
    roomy = limits(per_order_cap=Decimal(200_000), precautionary_limit=Decimal(200_000))

    from_all_cash = plan({AAA: 222}, prices=price, cash=Decimal(100_000), using=roomy)
    assert sent(from_all_cash) == []
    assert reasons(from_all_cash, AAA) == (
        f'cash would be short by 482.05070 {ON_BOTH_LEGS}',
    )

    # Sized as cash / (price x 1.005), rounded down, the buy passes.
    leaving_the_buffer = plan(
        {AAA: 220}, prices=price, cash=Decimal(100_000), using=roomy
    )
    assert sent(leaving_the_buffer) == [Order(AAA, Side.BUY, 220)]

    # With 5,000 the 11 whole shares leave 45.93, more than their buffer of 24.77.
    small = plan({AAA: 11}, prices=price, cash=Decimal(5_000), using=roomy)
    assert sent(small) == [Order(AAA, Side.BUY, 11)]


def blocked_when_sized_from(cash: Decimal, *, leave_the_buffer: bool) -> int:
    """Count the prices from 50.00 to 700.00, in steps of 0.07, at which the buy is blocked."""
    roomy = limits(
        minimum_trade_value=Decimal(0),
        per_order_cap=Decimal(1_000_000),
        precautionary_limit=Decimal(1_000_000),
    )
    budget = cash / (1 + RATE) if leave_the_buffer else cash
    blocked = 0
    for step in range(9_286):
        price = Decimal('50.00') + step * Decimal('0.07')
        shares = int(budget // price)
        result = plan({AAA: shares}, prices={AAA: price}, cash=cash, using=roomy)
        blocked += bool(result.blocked)
    return blocked


def test_how_often_a_buy_sized_from_all_the_cash_is_blocked():
    """The figures in design section 4.2: it depends on how much cash there is."""
    assert blocked_when_sized_from(Decimal(5_000), leave_the_buffer=False) == 921
    assert blocked_when_sized_from(Decimal(100_000), leave_the_buffer=False) == 8_821
    assert blocked_when_sized_from(Decimal(100_000), leave_the_buffer=True) == 0


def test_projected_cash_adds_sells_and_subtracts_buys():
    """Cash after the batch, at the prices used for share counts."""
    result = plan({AAA: 10, BBB: 0}, {BBB: 50}, cash=Decimal(1_000))

    assert result.projected_cash == Decimal(1_000) + 50 * 20 - 10 * 50


def test_a_sell_pays_for_a_buy_in_the_same_batch():
    """The proceeds of the sell count as cash."""
    result = plan({AAA: 20, BBB: 0}, {BBB: 60}, cash=Decimal(0))

    assert sent(result) == [Order(BBB, Side.SELL, 60), Order(AAA, Side.BUY, 20)]
    assert result.projected_cash == Decimal(200)


def test_the_buffer_covers_the_sells_that_fund_the_buys():
    """Sell 1,000 and buy 1,000: both legs can move against the account by 0.5%."""
    books: dict[str, Any] = {'targets': {AAA: 0, CCC: 100}, 'positions': {AAA: 20}}

    enough = plan(cash=Decimal(10), **books)
    assert sent(enough) == [Order(AAA, Side.SELL, 20), Order(CCC, Side.BUY, 100)]
    assert enough.projected_cash == Decimal(10)

    # 6 would cover a buffer on the buy alone (1,006 against 1,005), but not on both legs.
    short = plan(cash=Decimal(6), **books)
    assert sent(short) == [Order(AAA, Side.SELL, 20)]
    assert reasons(short, CCC) == (f'cash would be short by 4.000 {ON_BOTH_LEGS}',)
    assert short.projected_cash == Decimal(1_006)


def test_a_buy_already_working_is_paid_for_before_a_new_one():
    """The 60 on order cost 3,000; with the new 40 the account needs 5,025."""
    books: dict[str, Any] = {'working_buys': {AAA: 60}}

    assert sent(plan({AAA: 100}, cash=Decimal(2_500), **books)) == []
    assert sent(plan({AAA: 100}, cash=Decimal('5024.99'), **books)) == []

    enough = plan({AAA: 100}, cash=Decimal(5_025), **books)

    assert sent(enough) == [Order(AAA, Side.BUY, 40)]
    assert enough.projected_cash == Decimal(25)


def test_the_proceeds_of_a_sell_already_working_do_not_fund_a_buy():
    """The whole position is on its way out, but that money is not here yet."""
    books: dict[str, Any] = {
        'targets': {AAA: 0, BBB: 40},
        'positions': {AAA: 20},
        'working_sells': {AAA: 20},
    }

    waiting = plan(cash=Decimal(0), **books)
    assert sent(waiting) == []
    assert left_out(waiting) == [Order(BBB, Side.BUY, 40)]

    paid_from_cash = plan(cash=Decimal(804), **books)
    assert sent(paid_from_cash) == [Order(BBB, Side.BUY, 40)]


def test_projected_cash_counts_a_working_buy_when_nothing_new_is_ordered():
    """The 60 on order still have to be paid."""
    result = plan({AAA: 60}, working_buys={AAA: 60}, cash=Decimal(4_000))

    assert result == OrderPlan((), (), Decimal(1_000), Decimal(0))


def test_a_working_buy_that_cash_does_not_cover_is_reported_as_a_shortfall():
    """The program cannot block an order already working; it shows the gap."""
    books: dict[str, Any] = {'targets': {AAA: 10}, 'working_buys': {AAA: 10}}

    short = plan(cash=Decimal(100), **books)
    assert short == OrderPlan((), (), Decimal(-400), Decimal('402.500'))

    # 500 pays for the buy at the price given, but leaves nothing for the buffer.
    inside_the_buffer = plan(cash=Decimal(500), **books)
    assert inside_the_buffer == OrderPlan((), (), Decimal(0), Decimal('2.500'))

    covered = plan(cash=Decimal('502.50'), **books)
    assert covered.cash_shortfall == 0


def test_a_shortfall_counts_the_sells_the_batch_sends():
    """An exit worth 1,000 against a working buy worth 1,000: short by both buffers."""
    result = plan(
        {AAA: 0, BBB: 50},
        {AAA: 20},
        working_buys={BBB: 50},
        cash=Decimal(0),
    )

    assert sent(result) == [Order(AAA, Side.SELL, 20)]
    assert result.projected_cash == Decimal(0)
    assert result.cash_shortfall == Decimal('10.000')


def test_a_blocked_new_buy_is_not_a_shortfall():
    """Its shortfall is in its reason; nothing already working is uncovered."""
    result = plan({AAA: 20}, cash=Decimal(1_000))

    assert sent(result) == []
    assert result.cash_shortfall == 0


def test_a_batch_that_sends_buys_has_no_shortfall():
    """A buy is sent only when cash covers every buy with the buffer."""
    result = plan({AAA: 100}, working_buys={AAA: 60}, cash=Decimal(5_025))

    assert sent(result) == [Order(AAA, Side.BUY, 40)]
    assert result.cash_shortfall == 0


def test_the_proceeds_of_a_blocked_sell_do_not_fund_a_buy():
    """The projected cash is computed without the blocked orders."""
    result = plan({AAA: 10, BBB: 30}, {AAA: 250}, cash=Decimal(0))

    assert sent(result) == []
    assert reasons(result, AAA) == (
        'value 12000 is not under the per-order cap of 10000',
    )
    assert 'cash would be short' in reasons(result, BBB)[0]
    assert result.projected_cash == Decimal(0)


def test_a_shortfall_blocks_every_buy_even_one_that_cash_would_cover():
    """Which buy to drop is not the program's choice to make."""
    result = plan({AAA: 2, BBB: 200}, cash=Decimal(1_000))

    assert sent(result) == []
    assert left_out(result) == [Order(AAA, Side.BUY, 2), Order(BBB, Side.BUY, 200)]
    assert result.projected_cash == Decimal(1_000)


def test_when_cash_falls_short_the_sells_still_go():
    """A failing order is left out; the others are sent."""
    result = plan({AAA: 100, BBB: 0}, {BBB: 60}, cash=Decimal(0))

    assert sent(result) == [Order(BBB, Side.SELL, 60)]
    assert left_out(result) == [Order(AAA, Side.BUY, 100)]
    assert result.projected_cash == Decimal(1_200)


def test_projected_cash_leaves_out_blocked_orders():
    """A buy blocked by its cap costs nothing."""
    result = plan({AAA: 300, BBB: 10}, cash=Decimal(1_000))

    assert sent(result) == [Order(BBB, Side.BUY, 10)]
    assert result.projected_cash == Decimal(800)


# The order cap


def test_a_batch_may_send_as_many_orders_as_the_cap():
    """A cap of three allows three orders."""
    result = plan({AAA: 10, BBB: 10, CCC: 20}, using=limits(max_orders=3))

    assert len(result.orders) == 3


def test_a_batch_that_would_send_more_orders_than_the_cap_sends_nothing():
    """Sells are held back too, and each order says why."""
    result = plan({AAA: 10, BBB: 0, CCC: 20}, {BBB: 50}, using=limits(max_orders=2))

    assert sent(result) == []
    assert left_out(result) == [
        Order(AAA, Side.BUY, 10),
        Order(BBB, Side.SELL, 50),
        Order(CCC, Side.BUY, 20),
    ]
    assert all(
        b.reasons == ('the batch would send 3 orders, more than the cap of 2',)
        for b in result.blocked
    )
    assert result.projected_cash == Decimal(100_000)


def test_orders_blocked_for_another_reason_do_not_count_towards_the_cap():
    """Only orders that would be sent are counted."""
    result = plan({AAA: 10, BBB: 10, CCC: 1}, using=limits(max_orders=2))

    assert sent(result) == [Order(AAA, Side.BUY, 10), Order(BBB, Side.BUY, 10)]
    assert left_out(result) == [Order(CCC, Side.BUY, 1)]


def test_buys_that_cash_cannot_cover_do_not_count_towards_the_cap():
    """The cash check comes first, so two exits are not held back by buys that fail anyway."""
    result = plan(
        {AAA: 0, BBB: 0, CCC: 5_000},
        {AAA: 10, BBB: 10},
        prices={**PRICES, CCC: Decimal(1)},
        cash=Decimal(0),
        using=limits(max_orders=2),
    )

    assert sent(result) == [Order(AAA, Side.SELL, 10), Order(BBB, Side.SELL, 10)]
    assert left_out(result) == [Order(CCC, Side.BUY, 5_000)]


# Conditions that stop the run


def test_a_planning_stop_is_a_value_error():
    """A caller that only knows `ValueError` still stops."""
    assert issubclass(PlanningStopError, ValueError)


def test_negative_cash_stops_the_run():
    """Negative cash is a reconciliation difference; the owner deposits first."""
    with pytest.raises(PlanningStopError, match='cash is -50'):
        plan({AAA: 0}, {AAA: 10}, cash=Decimal(-50))


def test_a_short_position_stops_the_run():
    """The program never holds one."""
    with pytest.raises(PlanningStopError, match='short position of -10'):
        plan({AAA: 0}, {AAA: -10})


def test_working_sells_for_more_than_is_held_stop_the_run():
    """The account is heading short; a working buy does not change that."""
    with pytest.raises(PlanningStopError, match='working sells of 30'):
        plan({AAA: 0}, {AAA: 20}, working_sells={AAA: 30})
    with pytest.raises(PlanningStopError, match='working sells of 150'):
        plan({AAA: 100}, {AAA: 100}, working_buys={AAA: 100}, working_sells={AAA: 150})


def test_working_sells_for_exactly_what_is_held_are_fine():
    """The exit is already on its way."""
    assert sent(plan({AAA: 0}, {AAA: 30}, working_sells={AAA: 30})) == []


def test_a_held_instrument_without_a_target_stops_the_run():
    """A missing target must not sell a position by accident."""
    with pytest.raises(PlanningStopError, match=f'no target for instrument {BBB}'):
        plan({AAA: 10}, {BBB: 50})
    with pytest.raises(PlanningStopError, match=f'no target for instrument {AAA}'):
        plan({}, {AAA: 50})


def test_an_instrument_on_order_without_a_target_stops_the_run():
    """The same for an order still working, on either side."""
    with pytest.raises(PlanningStopError, match=f'no target for instrument {BBB}'):
        plan({AAA: 10}, working_buys={BBB: 5})
    with pytest.raises(PlanningStopError, match=f'no target for instrument {BBB}'):
        plan({AAA: 10}, {BBB: 5, AAA: 0}, working_sells={BBB: 5})


def test_an_empty_position_needs_no_target():
    """IB may list an instrument with nothing in it."""
    result = plan({AAA: 10}, {BBB: 0}, working_buys={BBB: 0}, working_sells={CCC: 0})

    assert sent(result) == [Order(AAA, Side.BUY, 10)]


def test_an_order_without_a_price_stops_the_run():
    """A missing price is a data failure, not a blocked order."""
    with pytest.raises(PlanningStopError, match=f'no price for instrument {AAA}'):
        plan({AAA: 10}, prices={})


def test_a_working_buy_without_a_price_stops_the_run():
    """It has to be paid for, so it has to be valued."""
    with pytest.raises(PlanningStopError, match=f'no price for instrument {BBB}'):
        plan({AAA: 10, BBB: 5}, working_buys={BBB: 5}, prices={AAA: Decimal(50)})


def test_an_empty_working_buy_needs_no_price():
    """IB may list an instrument with nothing on order."""
    result = plan({AAA: 10}, working_buys={BBB: 0}, prices={AAA: Decimal(50)})

    assert sent(result) == [Order(AAA, Side.BUY, 10)]


def test_an_order_for_exactly_the_bound_is_planned():
    """The bound itself is allowed; one share more is not."""
    result = plan(
        {AAA: 0},
        {AAA: MAX_SHARES},
        prices={AAA: Decimal('0.000001')},
        using=limits(
            per_order_cap=Decimal(2_000_000), precautionary_limit=Decimal(2_000_000)
        ),
    )

    assert sent(result) == [Order(AAA, Side.SELL, MAX_SHARES)]


def test_an_order_for_more_shares_than_the_bound_is_refused_by_name():
    """Each book is within the bound, but the difference is not."""
    with pytest.raises(ValueError, match=f'order for instrument {AAA} would be for'):
        plan({AAA: 0}, {AAA: MAX_SHARES}, working_buys={AAA: 1})


def test_an_instrument_off_the_list_without_a_price_stops_the_run_and_says_both():
    """The owner needs to know it is off the list, not only that a price is missing."""
    with pytest.raises(PlanningStopError, match="not on the program's list"):
        plan({OFF_LIST: 5})


def test_an_instrument_that_needs_no_order_needs_no_price():
    """Only orders and working buys are valued."""
    assert sent(plan({AAA: 10}, {AAA: 10}, prices={})) == []


# Malformed inputs


@pytest.mark.parametrize(
    'book', ['targets', 'positions', 'working_buys', 'working_sells']
)
@pytest.mark.parametrize('bad', [None, [(AAA, 1)], 5, 'AAA'])
def test_a_book_must_be_a_mapping(book: str, bad: Any):
    """A list of pairs is not a book."""
    books: dict[str, Any] = {
        'targets': {AAA: 10},
        'positions': {},
        'working_buys': {},
        'working_sells': {},
    }
    books[book] = bad

    with pytest.raises(TypeError, match=book):
        plan_orders(prices=PRICES, cash=Decimal(1_000), limits=limits(), **books)


@pytest.mark.parametrize(
    'book', ['targets', 'positions', 'working_buys', 'working_sells']
)
@pytest.mark.parametrize('bad', [True, 101.0, '101', None, Decimal(101), 0, -1])
def test_a_contract_id_must_be_a_positive_whole_number(book: str, bad: Any):
    """`True` would otherwise pass as contract id 1."""
    books: dict[str, Any] = {
        'targets': {AAA: 10},
        'positions': {},
        'working_buys': {},
        'working_sells': {},
    }
    books[book] = {bad: 1}

    with pytest.raises((TypeError, ValueError), match=book):
        plan_orders(prices=PRICES, cash=Decimal(1_000), limits=limits(), **books)


@pytest.mark.parametrize(
    'book', ['targets', 'positions', 'working_buys', 'working_sells']
)
@pytest.mark.parametrize('bad', [10.0, True, '10', None, MAX_SHARES + 1])
def test_share_counts_must_be_whole_numbers_within_the_bound(book: str, bad: Any):
    """IB reports share counts as floats; they are converted before planning."""
    books: dict[str, Any] = {
        'targets': {AAA: 10},
        'positions': {AAA: 5},
        'working_buys': {AAA: 1},
        'working_sells': {AAA: 1},
    }
    books[book] = {AAA: bad}

    with pytest.raises((TypeError, ValueError), match=book):
        plan_orders(prices=PRICES, cash=Decimal(1_000), limits=limits(), **books)


@pytest.mark.parametrize('book', ['working_buys', 'working_sells'])
def test_working_orders_are_counts_of_zero_or_more(book: str):
    """A direction is not expressed with a sign."""
    with pytest.raises(ValueError, match=book):
        plan({AAA: 10}, {AAA: 10}, **{book: {AAA: -1}})


@pytest.mark.parametrize(
    'bad',
    [
        50.0,
        50,
        '50',
        None,
        True,
        Decimal(0),
        Decimal(-1),
        Decimal('NaN'),
        Decimal('sNaN'),
        Decimal('Infinity'),
        Decimal('1E+18'),
        Decimal('0.0000000000001'),
    ],
)
@pytest.mark.parametrize('needed', [True, False])
def test_every_price_given_must_be_usable(bad: Any, *, needed: bool):
    """Also the price of an instrument that needs no order: a NaN is a data failure."""
    targets = {AAA: 10} if needed else {BBB: 5}

    with pytest.raises((TypeError, ValueError), match='price'):
        plan(targets, prices={AAA: bad, BBB: Decimal(20)})


@pytest.mark.parametrize('bad', [None, [(AAA, Decimal(50))], 50])
def test_prices_must_be_a_mapping(bad: Any):
    """Like the other books."""
    with pytest.raises(TypeError, match='prices'):
        plan_orders(
            targets={AAA: 10},
            positions={},
            working_buys={},
            working_sells={},
            prices=bad,
            cash=Decimal(1_000),
            limits=limits(),
        )


@pytest.mark.parametrize(
    'bad',
    [1000.0, 1000, None, Decimal('NaN'), Decimal('-Infinity'), Decimal('1E+18')],
)
def test_cash_must_be_a_finite_decimal_within_the_bound(bad: Any):
    """Cash is read from IB as a float and converted before planning."""
    with pytest.raises((TypeError, ValueError), match='cash'):
        plan({AAA: 10}, cash=bad)


@pytest.mark.parametrize('bad', [None, {}, 'limits'])
def test_limits_must_be_limits(bad: Any):
    """A look-alike could skip the checks made when limits are built."""
    with pytest.raises(TypeError, match='limits'):
        plan_orders(
            targets={AAA: 10},
            positions={},
            working_buys={},
            working_sells={},
            prices=PRICES,
            cash=Decimal(1_000),
            limits=bad,
        )


@pytest.mark.parametrize('bad', [None, 0, 1, 'yes'])
def test_manual_must_be_true_or_false(bad: Any):
    """A truthy value must not switch the caps."""
    with pytest.raises(TypeError, match='manual'):
        plan({AAA: 10}, manual=bad)


def test_the_inputs_are_not_changed():
    """The caller compares them again after approval."""
    targets, positions = {AAA: 10, BBB: 0}, {BBB: 5}
    buys: dict[int, int] = {}
    sells = {BBB: 1}

    plan(targets, positions, working_buys=buys, working_sells=sells)

    assert (targets, positions, buys, sells) == (
        {AAA: 10, BBB: 0},
        {BBB: 5},
        {},
        {BBB: 1},
    )


# Exact arithmetic


def test_the_result_does_not_depend_on_the_callers_decimal_context():
    """With four digits of precision 10004 x 10 would round to the cap."""
    cap = limits(per_order_cap=Decimal(100_040), precautionary_limit=Decimal(100_040))
    inputs: dict[str, Any] = {
        'targets': {AAA: 10_004},
        'prices': {AAA: Decimal(10)},
        'cash': Decimal(200_000),
        'using': cap,
    }
    normal = plan(**inputs)

    with decimal.localcontext() as context:
        context.prec = 4
        rounded = plan(**inputs)

    assert sent(normal) == []
    assert rounded == normal


def test_long_figures_are_not_rounded():
    """A product of more than 28 digits is still exact."""
    price = Decimal('123456.123456789012')
    shares = 999_999_999_999
    big = limits(
        per_order_cap=Decimal('1E+17') * 9,
        precautionary_limit=Decimal('1E+17') * 9,
    )

    result = plan(
        {AAA: shares}, prices={AAA: price}, cash=Decimal('1E+17') * 9, using=big
    )

    (planned,) = result.orders
    assert Fraction(planned.value) == shares * Fraction(price)
    assert Fraction(result.projected_cash) == 9 * Fraction(
        10
    ) ** 17 - shares * Fraction(price)


@pytest.mark.parametrize(
    'context',
    [
        decimal.Context(prec=6, traps=[decimal.Inexact]),
        decimal.Context(prec=3, traps=[decimal.Rounded]),
        decimal.Context(prec=28, Emax=2),
        decimal.Context(prec=1, rounding=decimal.ROUND_UP, traps=[]),
        decimal.Context(prec=28, Emin=-5, traps=[decimal.Subnormal]),
    ],
    ids=[
        'inexact trapped',
        'rounded trapped',
        'small Emax',
        'one digit',
        'subnormal trapped',
    ],
)
def test_checking_the_inputs_does_not_depend_on_the_callers_decimal_context(
    context: decimal.Context,
):
    """Neither the answer nor an error may come from someone else's settings."""
    inputs: dict[str, Any] = {
        'targets': {AAA: 10},
        'prices': {AAA: Decimal('100.123456789012')},
        'cash': Decimal('950000000000000000.000000000001'),
        'using': limits(precautionary_limit=Decimal('999999999999999999.999999999999')),
    }
    normal = plan(**inputs)

    with decimal.localcontext(context) as active:
        active.clear_flags()
        hostile = plan(**inputs)
        flags_raised = [signal for signal, raised in active.flags.items() if raised]

    assert sent(normal) == [Order(AAA, Side.BUY, 10)]
    assert hostile == normal
    assert flags_raised == []


@pytest.mark.parametrize(
    'bad',
    [
        Decimal('1E+2000000'),
        Decimal('-1E+2000000'),
        Decimal('1E-999999999999999999'),
        Decimal('0E-1000'),
        Decimal(10) ** 18,
        Decimal('1' + '0' * 99),
    ],
)
def test_an_amount_far_outside_the_bounds_is_refused_as_a_value_error(bad: Decimal):
    """Refusing it must not overflow, run out of memory or take long."""
    with pytest.raises(ValueError, match='cash'):
        plan({AAA: 10}, cash=bad)
    with pytest.raises(ValueError, match='price'):
        plan({AAA: 10}, prices={AAA: bad})
    with pytest.raises(ValueError, match='per_order_cap'):
        limits(per_order_cap=bad)


def test_an_amount_with_a_huge_exponent_is_refused_with_a_short_message():
    """Written out in full, 1E+999999999 would need a gigabyte."""
    with pytest.raises(ValueError, match='cash') as refused:
        plan({AAA: 10}, cash=Decimal('1E+999999999'))

    assert len(str(refused.value)) < 200


def test_a_contract_id_must_be_below_the_bound():
    """IB contract ids are far below it."""
    assert Order(MAX_CONTRACT_ID - 1, Side.BUY, 1).contract_id == MAX_CONTRACT_ID - 1
    with pytest.raises(ValueError, match='contract_id'):
        Order(MAX_CONTRACT_ID, Side.BUY, 1)


def test_the_amount_bound_does_not_depend_on_the_context_at_import():
    """Written as a literal: `Decimal(10) ** 18` would be computed in whatever context is active."""
    assert MAX_AMOUNT.as_tuple() == Decimal('1E+18').as_tuple()


def test_a_value_python_cannot_print_is_still_refused_by_name():
    """A subclass of int, or a fraction with thousands of digits, has no short text."""

    class Shares(int):
        pass

    with pytest.raises(TypeError, match=r'targets for 101 .* a whole number of'):
        plan({AAA: Shares(10**300_000)})
    with pytest.raises(
        TypeError, match='cash must be a Decimal, got a Fraction too large'
    ):
        plan({AAA: 10}, cash=Fraction(10**5_000, 3))


def test_a_number_too_large_to_print_is_refused_without_printing_it():
    """Turning 10**300000 into text would itself fail, and slowly."""
    huge = 10**300_000

    with pytest.raises(ValueError, match=r'targets for 101 .* a whole number of'):
        plan({AAA: huge})
    with pytest.raises(ValueError, match='targets must hold IB contract ids'):
        plan({huge: 1})
    with pytest.raises(ValueError, match='max_orders'):
        limits(max_orders=huge)
    with pytest.raises(ValueError, match='instruments'):
        limits(instruments=frozenset({huge}))
    with pytest.raises(ValueError, match='contract_id'):
        Order(huge, Side.BUY, 1)


# Limits and orders


@pytest.mark.parametrize(
    'bad',
    [[AAA], {AAA}, (AAA,), frozenset({'AAA'}), frozenset({True}), frozenset({0}), None],
)
def test_the_instrument_list_must_be_a_frozenset_of_contract_ids(bad: Any):
    """A set of names would silently block every order."""
    with pytest.raises((TypeError, ValueError), match='instruments'):
        limits(instruments=bad)


def test_caps_may_be_equal_to_each_other():
    """A manual cap equal to the per-order cap, and that equal to IBKR's limit."""
    same = Decimal(1_000)

    built = limits(manual_buy_cap=same, per_order_cap=same, precautionary_limit=same)

    assert built.manual_buy_cap == built.per_order_cap == built.precautionary_limit


def test_the_minimum_must_be_below_the_manual_cap():
    """A buy must be worth at least the minimum and less than the cap."""
    assert limits(minimum_trade_value=Decimal('499.99')).minimum_trade_value < 500
    with pytest.raises(ValueError, match='limits must satisfy'):
        limits(minimum_trade_value=Decimal(500))


def test_limits_changed_after_they_were_built_are_checked_again():
    """An object restored from storage does not pass through its constructor."""
    for name, bad in (
        ('per_order_cap', Decimal('Infinity')),
        ('precautionary_limit', 1e9),
        ('max_orders', 0),
        ('cash_buffer_rate', Decimal(-5)),
        ('instruments', [AAA]),
    ):
        changed = limits()
        object.__setattr__(changed, name, bad)

        with pytest.raises((TypeError, ValueError), match=name):
            plan({AAA: 10}, using=changed)


@pytest.mark.parametrize(
    'changes',
    [
        {'per_order_cap': Decimal(30_000)},
        {'manual_buy_cap': Decimal(10_001)},
        {'minimum_trade_value': Decimal(501)},
        {'minimum_trade_value': Decimal(40_000)},
    ],
)
def test_limits_that_contradict_each_other_are_refused(changes: dict[str, Decimal]):
    """A minimum above a cap would leave only full exits able to pass."""
    with pytest.raises(ValueError, match='limits must satisfy'):
        limits(**changes)


@pytest.mark.parametrize(
    'name',
    ['per_order_cap', 'precautionary_limit', 'minimum_trade_value', 'manual_buy_cap'],
)
@pytest.mark.parametrize(
    'bad', [Decimal(-1), Decimal('NaN'), Decimal('1E+18'), 100.0, 100, None]
)
def test_a_limit_must_be_a_finite_decimal_of_zero_or_more(name: str, bad: Any):
    """A limit that is not a number limits nothing."""
    with pytest.raises((TypeError, ValueError), match=name):
        limits(**{name: bad})


def test_a_buffer_of_zero_is_allowed_and_one_or_more_is_not():
    """The owner may run without a buffer; a buffer of 100% is a typing error."""
    assert limits(cash_buffer_rate=Decimal(0)).cash_buffer_rate == 0
    for bad in (Decimal(1), Decimal(5), Decimal('-0.01'), 0.005, None):
        with pytest.raises((TypeError, ValueError), match='cash_buffer_rate'):
            limits(cash_buffer_rate=bad)


@pytest.mark.parametrize('bad', [0, -1, 2.0, True, None])
def test_the_order_cap_must_be_a_whole_number_of_at_least_one(bad: Any):
    """Zero orders is not a cap; it is a switch."""
    with pytest.raises((TypeError, ValueError), match='max_orders'):
        limits(max_orders=bad)


@pytest.mark.parametrize(
    ('contract_id', 'side', 'quantity'),
    [
        (AAA, Side.BUY, 0),
        (AAA, Side.BUY, -5),
        (AAA, Side.BUY, 1.0),
        (AAA, 'buy', 1),
        (True, Side.BUY, 1),
        (0, Side.SELL, 1),
    ],
)
def test_an_order_that_is_not_one_cannot_be_built(
    contract_id: Any, side: Any, quantity: Any
):
    """The ledger will build orders too."""
    with pytest.raises((TypeError, ValueError)):
        Order(contract_id, side, quantity)


# Generated accounts against an independent reference

KINDS = {
    "not on the program's list": 'list',
    'is negative': 'negative',
    'is more than the position': 'oversell',
    'precautionary limit': 'precautionary',
    'is not under the': 'cap',
    'below the minimum trade value': 'minimum',
    'cash would be short': 'cash',
    'more than the cap of': 'count',
}


def kinds(planned: PlannedOrder) -> set[str]:
    """Name the checks a planned order failed, from its reasons."""
    found: set[str] = set()
    for reason in planned.reasons:
        (kind,) = [name for text, name in KINDS.items() if text in reason]
        found.add(kind)
    return found


def random_account(rng: random.Random) -> dict[str, Any]:
    """Build one account and its limits from invented figures."""
    ids = rng.sample(range(1, 12), rng.randint(1, 6))
    prices = {i: Decimal(rng.randint(100, 2_000_000)) / 10_000 for i in ids}
    positions = {i: rng.choice([0, 0, rng.randint(1, 300)]) for i in ids}
    working_sells = {
        i: rng.choice([0, 0, 0, rng.randint(0, positions[i])]) for i in ids
    }
    working_buys = {i: rng.choice([0, 0, 0, 0, rng.randint(1, 40)]) for i in ids}
    targets = {
        i: rng.choice([0, positions[i], positions[i], rng.randint(0, 400), -3])
        for i in ids
    }
    cap = Decimal(rng.choice([2_000, 20_000, 200_000]))
    manual_cap = min(cap, Decimal(rng.choice([500, 5_000])))
    return {
        'targets': targets,
        'positions': positions,
        'working_buys': working_buys,
        'working_sells': working_sells,
        'prices': prices,
        'cash': Decimal(rng.choice([0, 500, 20_000, 500_000])),
        'limits': Limits(
            instruments=frozenset(i for i in ids if rng.random() < 0.93),
            per_order_cap=cap,
            precautionary_limit=cap * rng.choice([1, 2, 10]),
            max_orders=rng.randint(1, 6),
            minimum_trade_value=Decimal(rng.choice([0, 50, 400])),
            cash_buffer_rate=Decimal(rng.choice(['0', '0.005', '0.1'])),
            manual_buy_cap=manual_cap,
        ),
        'manual': rng.random() < 0.2,
    }


def failed_checks(account: dict[str, Any], order: Order, value: Fraction) -> set[str]:
    """Name the per-order checks of section 4.2 that one order fails."""
    lim: Limits = account['limits']
    i = order.contract_id
    target, held = account['targets'][i], account['positions'][i]
    selling = order.side == Side.SELL
    failed: dict[str, bool] = {
        'list': i not in lim.instruments,
        'negative': target < 0,
        'oversell': selling and order.quantity + account['working_sells'][i] > held,
        'precautionary': value > Fraction(lim.precautionary_limit),
    }
    if not (selling and target == 0):
        manual_buy = account['manual'] and not selling
        cap = lim.manual_buy_cap if manual_buy else lim.per_order_cap
        failed['cap'] = value >= Fraction(cap)
        failed['minimum'] = value < Fraction(lim.minimum_trade_value)
    return {name for name, fails in failed.items() if fails}


def formula_orders(account: dict[str, Any]) -> list[tuple[Order, Fraction, set[str]]]:
    """Apply the formula of section 3 and the per-order checks, by contract id."""
    rows: list[tuple[Order, Fraction, set[str]]] = []
    for i in sorted(account['targets']):
        on_the_way = account['working_buys'][i] - account['working_sells'][i]
        difference = account['targets'][i] - (account['positions'][i] + on_the_way)
        if difference:
            order = Order(i, Side.BUY if difference > 0 else Side.SELL, abs(difference))
            value = order.quantity * Fraction(account['prices'][i])
            rows.append((order, value, failed_checks(account, order, value)))
    return rows


def expected_plan(
    account: dict[str, Any],
) -> tuple[list[Order], dict[Order, set[str]], Fraction, Fraction]:
    """Work out the plan from design sections 3 and 4.2, in exact fractions."""
    lim: Limits = account['limits']
    rate = Fraction(lim.cash_buffer_rate)
    cash = Fraction(account['cash'])
    rows = formula_orders(account)
    working = sum(
        (
            shares * Fraction(account['prices'][i])
            for i, shares in account['working_buys'].items()
        ),
        Fraction(0),
    )

    def total(side: Side) -> Fraction:
        return sum((v for o, v, f in rows if not f and o.side == side), Fraction(0))

    def spare() -> Fraction:
        buys = total(Side.BUY) + working
        return cash + total(Side.SELL) * (1 - rate) - buys * (1 + rate)

    if spare() < 0:
        for order, _value, failed in rows:
            if not failed and order.side == Side.BUY:
                failed.add('cash')
    passing = [failed for _order, _value, failed in rows if not failed]
    if len(passing) > lim.max_orders:
        for failed in passing:
            failed.add('count')

    orders = [o for o, _v, f in rows if not f]
    orders.sort(key=lambda order: order.side != Side.SELL)
    projected = cash + total(Side.SELL) - total(Side.BUY) - working
    return (
        orders,
        {o: f for o, _v, f in rows if f},
        projected,
        max(Fraction(0), -spare()),
    )


def test_generated_accounts_match_an_independent_reference():
    """Each plan equals one worked out separately: what is sent, what is blocked and why."""
    rng = random.Random(20261211)  # noqa: S311 - a reproducible test, not cryptography
    seen: dict[str, int] = dict.fromkeys(
        [
            *KINDS.values(),
            'sell',
            'buy',
            'both sides',
            'sells go',
            'two-sided',
            'short',
        ],
        0,
    )

    for _ in range(4_000):
        account = random_account(rng)
        before = repr(account)
        result = plan_orders(**account)
        orders, blocked, projected, shortfall = expected_plan(account)

        assert sent(result) == orders
        assert {planned.order: kinds(planned) for planned in result.blocked} == blocked
        assert left_out(result) == sorted(blocked, key=lambda order: order.contract_id)
        assert Fraction(result.projected_cash) == projected
        assert Fraction(result.cash_shortfall) == shortfall
        assert repr(account) == before

        for planned in (*result.orders, *result.blocked):
            i = planned.order.contract_id
            assert planned.price == account['prices'][i]
            assert planned.value == planned.order.quantity * planned.price
            assert planned.target == account['targets'][i]
            assert planned.position == account['positions'][i]
            assert planned.working_buys == account['working_buys'][i]
            assert planned.working_sells == account['working_sells'][i]
            assert planned.full_exit == (
                planned.order.side == Side.SELL and planned.target == 0
            )

        # The same account in another order gives the same plan.
        shuffled: dict[str, Any] = dict(account)
        for name in ('targets', 'positions', 'working_buys', 'working_sells', 'prices'):
            shuffled[name] = dict(reversed(list(account[name].items())))
        assert plan_orders(**shuffled) == result

        sides = {order.side for order in orders}
        for failed in blocked.values():
            for kind in failed:
                seen[kind] += 1
        seen['sell'] += Side.SELL in sides
        seen['buy'] += Side.BUY in sides
        seen['both sides'] += len(sides) == 2
        seen['sells go'] += Side.SELL in sides and any(
            'cash' in f for f in blocked.values()
        )
        seen['short'] += shortfall > 0
        seen['two-sided'] += any(
            account['working_buys'][order.contract_id]
            and account['working_sells'][order.contract_id]
            for order in orders
        )

    # Every rule was reached often enough for the comparison to mean something.
    assert all(count >= 25 for count in seen.values()), seen


# Sells first: a batch of the rule never sells and buys.


def first_sells(targets: Any, positions: Any, **changes: Any) -> OrderPlan:
    """Plan with the buys held back while something is to be sold."""
    return plan_orders(
        targets=targets,
        positions=positions,
        working_buys={},
        working_sells={},
        prices=PRICES,
        cash=Decimal(100_000),
        limits=limits(**changes),
        sells_first=True,
    )


def test_a_buy_waits_while_something_is_to_be_sold():
    """Cash would cover it; the sell has to fill first all the same."""
    result = first_sells({AAA: 0, BBB: 10}, {AAA: 10})

    assert sent(result) == [Order(AAA, Side.SELL, 10)]
    assert left_out(result) == [Order(BBB, Side.BUY, 10)]
    assert reasons(result, BBB)[0].startswith('waits for a later batch')


def test_a_buy_goes_out_when_nothing_is_to_be_sold():
    """The flag alone holds nothing back."""
    result = first_sells({AAA: 10, BBB: 10}, {AAA: 10})

    assert sent(result) == [Order(BBB, Side.BUY, 10)]


def test_a_buy_waits_for_a_sell_that_a_check_blocked():
    """What was to be sold is still held, so the buy would come on top of it."""
    result = first_sells(
        {AAA: 0, BBB: 10},
        {AAA: 100},
        precautionary_limit=100 * PRICES[AAA] - 1,
        per_order_cap=100 * PRICES[AAA] - 1,
    )

    assert sent(result) == []
    assert left_out(result) == [Order(AAA, Side.SELL, 100), Order(BBB, Side.BUY, 10)]


def test_a_sell_too_small_to_trade_does_not_hold_a_buy_back():
    """It would do so in every batch to come."""
    result = first_sells(
        {AAA: 9, BBB: 10}, {AAA: 10}, minimum_trade_value=PRICES[AAA] + 1
    )

    assert sent(result) == [Order(BBB, Side.BUY, 10)]
    assert left_out(result) == [Order(AAA, Side.SELL, 1)]
