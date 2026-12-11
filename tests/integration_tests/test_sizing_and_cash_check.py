"""Target sizing together with the order formula's cash check."""

import random
from decimal import Decimal

from quant_trading.orders.planning import Limits, plan_orders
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
