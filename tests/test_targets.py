"""The target function of design sections 3, 4.2 and 8.3."""

import decimal
import random
from decimal import Decimal
from typing import Any

import pytest

from quant_trading.ledger import Target
from quant_trading.orders import Limits, plan_orders
from quant_trading.targets import Weight, net_targets, sizing_capital, target_shares

SPY, QQQ = 756733, 320227571
RATE = Decimal('0.005')
ONE = Decimal(1)
NOT_AN_ID: Any = True


def shares(weight: str, price: str, capital: str, rate: Decimal = RATE) -> int:
    """Size one weight of one strategy in SPY."""
    (target,) = target_shares(
        [Weight('sma210', SPY, Decimal(weight))],
        {SPY: Decimal(price)},
        capital=Decimal(capital),
        cash_buffer_rate=rate,
    )
    return target.quantity


# The capital layer.


def test_the_capital_is_the_smaller_of_the_cap_and_the_net_value():
    """Gains and losses move the size up to the cap; money beyond the cap is left alone."""
    assert sizing_capital(
        configured_cap=Decimal(5000), net_value=Decimal(4200)
    ) == Decimal(4200)
    assert sizing_capital(
        configured_cap=Decimal(5000), net_value=Decimal(9000)
    ) == Decimal(5000)
    assert sizing_capital(
        configured_cap=Decimal(5000), net_value=Decimal(5000)
    ) == Decimal(5000)


@pytest.mark.parametrize(
    ('cap', 'net'),
    [
        (Decimal(0), Decimal(100)),
        (Decimal(100), Decimal(0)),
        (Decimal(100), Decimal(-5)),
        (Decimal(-1), Decimal(100)),
        (5000, Decimal(100)),
        (Decimal(100), 4200.0),
        (Decimal('NaN'), Decimal(100)),
        (Decimal(100), Decimal('Infinity')),
    ],
)
def test_a_capital_that_is_not_a_positive_amount_is_refused(cap: Any, net: Any):
    """An account with no value has nothing to size from."""
    with pytest.raises((TypeError, ValueError)):
        sizing_capital(configured_cap=cap, net_value=net)


# Weights to shares.


def test_shares_are_the_weighted_capital_over_the_buffered_price_rounded_down():
    """5,000 at 498.10 with a 0.5% buffer: 5000 / 500.5905 = 9.98..., so 9 shares."""
    targets = target_shares(
        [Weight('sma210', SPY, ONE)],
        {SPY: Decimal('498.10')},
        capital=Decimal(5000),
        cash_buffer_rate=RATE,
    )

    assert targets == [Target('sma210', SPY, 9, Decimal('498.10'))]


@pytest.mark.parametrize(
    ('weight', 'price', 'capital', 'expected'),
    [
        ('1', '100', '1005', 10),
        ('1', '100', '1004.99', 9),
        ('1', '100', '100.5', 1),
        ('1', '100', '100.49', 0),
        ('0.5', '100', '1005', 5),
        ('0.5', '100', '1004.99', 4),
        ('0', '100', '5000', 0),
        ('1', '0.01', '5000', 497512),
        ('0.000001', '100', '5000', 0),
    ],
)
def test_the_boundary_is_exact(weight: str, price: str, capital: str, expected: int):
    """One cent less than a whole share's worth buys one share fewer."""
    assert shares(weight, price, capital) == expected


def test_a_weight_of_zero_keeps_its_instrument_as_a_target_of_zero():
    """Otherwise the order formula would not sell the position."""
    targets = target_shares(
        [Weight('sma210', SPY, Decimal(0))],
        {SPY: Decimal(500)},
        capital=Decimal(5000),
        cash_buffer_rate=RATE,
    )

    assert targets == [Target('sma210', SPY, 0, Decimal(500))]
    assert net_targets(targets) == {SPY: 0}


def test_without_a_buffer_the_whole_capital_is_used():
    """The rate may be zero."""
    assert shares('1', '100', '1000', rate=Decimal(0)) == 10


def test_the_result_does_not_depend_on_the_callers_decimal_context():
    """With two digits of precision this would be 120000 // 500 = 240."""
    with decimal.localcontext(decimal.Context(prec=2, traps=[])):
        coarse = shares('1', '498.17', '123456.78')

    assert coarse == 246


def test_several_strategies_are_sized_one_by_one_and_then_netted():
    """Each strategy's weights apply to the whole capital."""
    weights = [
        Weight('sma210', SPY, Decimal('0.6')),
        Weight('sma210', QQQ, Decimal('0.4')),
        Weight('other', SPY, Decimal('0.1')),
    ]
    prices = {SPY: Decimal(100), QQQ: Decimal(50)}

    targets = target_shares(
        weights, prices, capital=Decimal(10050), cash_buffer_rate=RATE
    )

    assert [(t.strategy_id, t.contract_id, t.quantity) for t in targets] == [
        ('sma210', SPY, 60),
        ('sma210', QQQ, 80),
        ('other', SPY, 10),
    ]
    assert net_targets(targets) == {SPY: 70, QQQ: 80}
    assert net_targets([]) == {}


def test_a_strategys_weights_add_up_to_one_at_most():
    """More would be leverage, which is out of scope."""
    prices = {SPY: Decimal(100), QQQ: Decimal(50)}
    over = [Weight('s', SPY, Decimal('0.6')), Weight('s', QQQ, Decimal('0.400001'))]
    full = [Weight('s', SPY, Decimal('0.6')), Weight('s', QQQ, Decimal('0.4'))]

    with pytest.raises(ValueError, match='add up to more than 1'):
        target_shares(over, prices, capital=Decimal(1000), cash_buffer_rate=RATE)
    assert (
        len(target_shares(full, prices, capital=Decimal(1000), cash_buffer_rate=RATE))
        == 2
    )


def test_every_weight_is_checked_before_any_share_is_counted():
    """The error does not depend on which weight comes first."""
    prices = {SPY: Decimal(100)}
    weights = [Weight('s', SPY, Decimal('0.6')), Weight('s', QQQ, Decimal('0.6'))]

    for order in (weights, weights[::-1]):
        with pytest.raises(ValueError, match=f'no price for instrument {QQQ}'):
            target_shares(order, prices, capital=Decimal(1000), cash_buffer_rate=RATE)
    with pytest.raises(ValueError, match=f'the weight of s in {SPY} is more than 1'):
        target_shares(
            [Weight('s', SPY, Decimal('1.5'))],
            prices,
            capital=Decimal(1000),
            cash_buffer_rate=RATE,
        )


@pytest.mark.parametrize('name', ['s ', ' s', '', ' '])
def test_a_strategy_id_has_no_spaces_around_it(name: str):
    """`s` and `s ` would count as two strategies."""
    with pytest.raises(TypeError, match='strategy_id'):
        target_shares(
            [Weight(name, SPY, ONE)],
            {SPY: Decimal(100)},
            capital=Decimal(1000),
            cash_buffer_rate=RATE,
        )


def test_while_the_cap_binds_the_target_is_a_constant_value():
    """A 1% rise sells about 1% of the shares, and a fall buys them back."""
    at_500 = shares('1', '500', '100000')
    at_505 = shares('1', '505', '100000')
    at_495 = shares('1', '495', '100000')

    assert (at_500, at_505, at_495) == (199, 197, 201)


def test_while_the_net_value_binds_a_price_move_barely_moves_the_target():
    """All in one instrument: the net value moves with the price, so the shares stay."""
    held, cash = 199, Decimal('0.50')
    for price in (Decimal(495), Decimal(500), Decimal(505)):
        capital = sizing_capital(
            configured_cap=Decimal(10**9), net_value=cash + held * price
        )
        (target,) = target_shares(
            [Weight('s', SPY, ONE)],
            {SPY: price},
            capital=capital,
            cash_buffer_rate=RATE,
        )
        assert held - target.quantity in {0, 1}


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


def test_a_strategy_has_one_weight_per_instrument():
    """Two would contradict each other."""
    twice = [Weight('s', SPY, Decimal('0.2')), Weight('s', SPY, Decimal('0.3'))]

    with pytest.raises(ValueError, match='two weights for instrument'):
        target_shares(
            twice, {SPY: Decimal(100)}, capital=Decimal(1000), cash_buffer_rate=RATE
        )


@pytest.mark.parametrize(
    'weight',
    [Decimal('1.01'), Decimal(-1), Decimal('NaN'), 1, 0.5, None, True],
)
def test_a_weight_outside_zero_to_one_is_refused(weight: Any):
    """A weight is a share of the capital."""
    with pytest.raises((TypeError, ValueError)):
        target_shares(
            [Weight('s', SPY, weight)],
            {SPY: Decimal(100)},
            capital=Decimal(1000),
            cash_buffer_rate=RATE,
        )


@pytest.mark.parametrize(
    'changes',
    [
        {'prices': {}},
        {'prices': {SPY: Decimal(0)}},
        {'prices': {SPY: 100.0}},
        {'prices': {SPY: Decimal(-5)}},
        {'capital': Decimal(0)},
        {'capital': 1000},
        {'cash_buffer_rate': Decimal(1)},
        {'cash_buffer_rate': Decimal('-0.01')},
        {'cash_buffer_rate': 0.005},
        {'weights': [Weight('', SPY, ONE)]},
        {'weights': [Weight('s', 0, ONE)]},
        {'weights': [Weight('s', NOT_AN_ID, ONE)]},
    ],
)
def test_wrong_kinds_of_values_are_refused(changes: dict[str, Any]):
    """IB reports prices as floats; they are converted before they reach here."""
    arguments: dict[str, Any] = {
        'weights': [Weight('s', SPY, ONE)],
        'prices': {SPY: Decimal(100)},
        'capital': Decimal(1000),
        'cash_buffer_rate': RATE,
    }
    arguments.update(changes)

    with pytest.raises((TypeError, ValueError)):
        target_shares(
            arguments['weights'],
            arguments['prices'],
            capital=arguments['capital'],
            cash_buffer_rate=arguments['cash_buffer_rate'],
        )


def test_a_target_beyond_the_share_bound_is_refused():
    """A price of nearly nothing and a huge capital."""
    with pytest.raises(ValueError, match='more than'):
        shares('1', '0.000001', '99999999999999999')


# Together with the order formula.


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
