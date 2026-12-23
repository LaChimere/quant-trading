"""Target sizing together with the order formula's cash check."""

import random
from decimal import Decimal

from quant_trading.orders.planning import Limits, OrderPlan, Side, plan_orders
from quant_trading.strategy.targets import (
    Weight,
    net_targets,
    sizing_capital,
    target_shares,
)

SPY = 756733
RATE = Decimal('0.005')
ONE = Decimal(1)


def test_a_buy_sized_this_way_always_passes_the_cash_check():
    """One instrument, any position already held, capital no larger than the net value."""
    rng = random.Random(20261211)  # noqa: S311 - a reproducible test, not cryptography
    limits = Limits(
        instruments=frozenset({SPY}),
        per_order_cap=Decimal(10**9),
        precautionary_limit=Decimal(10**9),
        max_orders=5,
        minimum_trade_value=Decimal('0.01'),
        cash_buffer_rate=RATE,
        manual_buy_cap=Decimal(10**8),
    )
    for _ in range(3000):
        price = Decimal(rng.randint(5000, 70000)) / 100
        held = rng.randint(0, 50)
        cash = Decimal(rng.randint(0, 3_000_000)) / 100
        net_value = cash + held * price
        if net_value == 0:
            continue
        cap = Decimal(rng.randint(100, 5_000_000)) / 100
        capital = sizing_capital(configured_cap=cap, net_value=net_value)
        targets = target_shares(
            [Weight('sma210', SPY, ONE)],
            {SPY: price},
            capital=capital,
            cash_buffer_rate=RATE,
        )

        plan = plan_orders(
            targets=net_targets(targets),
            positions={SPY: held} if held else {},
            working_buys={},
            working_sells={},
            prices={SPY: price},
            cash=cash,
            limits=limits,
        )

        assert plan.blocked == (), (price, held, cash, cap)
        assert plan.cash_shortfall == 0


def test_a_buy_can_be_blocked_when_the_net_value_was_taken_at_a_higher_price():
    """Blocked, not overspent: 100 shares marked at 102 and sized at 100 want a 101st."""
    limits = Limits(
        instruments=frozenset({SPY}),
        per_order_cap=Decimal(10**9),
        precautionary_limit=Decimal(10**9),
        max_orders=5,
        minimum_trade_value=Decimal('0.01'),
        cash_buffer_rate=RATE,
        manual_buy_cap=Decimal(10**8),
    )
    capital = sizing_capital(
        configured_cap=Decimal(10**9), net_value=Decimal(100 * 102)
    )
    targets = target_shares(
        [Weight('s', SPY, ONE)],
        {SPY: Decimal(100)},
        capital=capital,
        cash_buffer_rate=RATE,
    )

    plan = plan_orders(
        targets=net_targets(targets),
        positions={SPY: 100},
        working_buys={},
        working_sells={},
        prices={SPY: Decimal(100)},
        cash=Decimal(0),
        limits=limits,
    )

    assert net_targets(targets) == {SPY: 101}
    assert plan.orders == ()
    assert len(plan.blocked) == 1


def test_the_buy_after_a_switch_is_always_covered():
    """The weights of one signal add up to nearly the whole capital and fit the cash.

    Each round sells what the new signal does not want, at the prices it was
    sized at and with a commission, lets SPY move by up to 5%, and sizes the
    buy again.
    """
    reserve = 2
    rng = random.Random(20261223)  # noqa: S311 - a reproducible test, not cryptography
    limits = Limits(
        instruments=frozenset({SPY, reserve}),
        per_order_cap=Decimal(10**9),
        precautionary_limit=Decimal(10**9),
        max_orders=4,
        minimum_trade_value=Decimal(100),
        cash_buffer_rate=RATE,
        manual_buy_cap=Decimal(10**8),
    )

    def planned(
        weights: dict[int, str],
        held: dict[int, int],
        cash: Decimal,
        prices: dict[int, Decimal],
    ) -> tuple[dict[int, int], OrderPlan]:
        capital = cash + sum(held[key] * prices[key] for key in held)
        targets = net_targets(
            target_shares(
                [Weight('ma', key, Decimal(weight)) for key, weight in weights.items()],
                prices,
                capital=capital,
                cash_buffer_rate=RATE,
            )
        )
        plan = plan_orders(
            targets=targets,
            positions=held,
            working_buys={},
            working_sells={},
            prices=prices,
            cash=cash,
            limits=limits,
            sells_first=True,
        )
        return targets, plan

    for _ in range(2000):
        prices = {
            SPY: Decimal(rng.randint(30000, 90000)) / 100,
            reserve: Decimal(rng.randint(10020, 10070)) / 100,
        }
        value = Decimal(rng.randint(15_000, 300_000))
        hold = rng.random() < 0.5
        before = {SPY: '0', reserve: '0.99'} if hold else {SPY: '0.9', reserve: '0.09'}
        after = {SPY: '0.9', reserve: '0.09'} if hold else {SPY: '0', reserve: '0.99'}
        held, _ = planned(before, {SPY: 0, reserve: 0}, value, prices)
        cash = value - sum(held[key] * prices[key] for key in held)

        aimed, first = planned(after, held, cash, prices)
        assert {order.order.side for order in first.orders} == {Side.SELL}
        for order in first.orders:
            held[order.order.contract_id] -= order.order.quantity
            cash += order.value - 1

        prices[SPY] = (prices[SPY] * rng.randint(95, 105) / 100).quantize(
            Decimal('0.01')
        )
        sold = reserve if hold else SPY
        targets, _ = planned(after, held, cash, prices)
        second = plan_orders(
            targets=targets | {sold: aimed[sold]},
            positions=held,
            working_buys={},
            working_sells={},
            prices=prices,
            cash=cash,
            limits=limits,
            sells_first=True,
        )
        assert second.blocked == (), (hold, value, prices)
        assert [order.order.side for order in second.orders] == [Side.BUY]


def test_the_cash_left_out_pays_for_an_opening_gap_and_the_fees():
    """90% and 9% bought from cash alone: SPY may open 1.5% higher, and fees fit.

    With 10% of the reserve the same account would borrow (project lead,
    2026-12-24). A larger gap still can (D16).
    """
    reserve = 2
    rng = random.Random(20261224)  # noqa: S311 - a reproducible test, not cryptography

    def left(share: str, cash: Decimal, prices: dict[int, Decimal]) -> Decimal:
        weights = [
            Weight('ma', SPY, Decimal('0.9')),
            Weight('ma', reserve, Decimal(share)),
        ]
        bought = target_shares(weights, prices, capital=cash, cash_buffer_rate=RATE)
        paid = sum(
            target.quantity
            * target.price
            * (Decimal('1.015') if target.contract_id == SPY else 1)
            for target in bought
        )
        return cash - paid - 2

    borrowed = 0
    for _ in range(2000):
        prices = {
            SPY: Decimal(rng.randint(30000, 90000)) / 100,
            reserve: Decimal(rng.randint(10020, 10070)) / 100,
        }
        cash = Decimal(rng.randint(15_000, 300_000))
        assert left('0.09', cash, prices) >= 0, (cash, prices)
        borrowed += left('0.10', cash, prices) < 0
    assert borrowed
