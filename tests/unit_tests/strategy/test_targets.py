"""The target function of design sections 3, 4.2 and 8.3."""

import decimal
from decimal import Decimal
from typing import Any

import pytest

from quant_trading.common.records import Target
from quant_trading.strategy.targets import (
    Room,
    Weight,
    follow_up_goal,
    is_reached,
    needs_rebalance,
    net_targets,
    sizing_capital,
    target_shares,
    weekly_goal,
    within_room,
)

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


# With a reserve instrument.

HOLD = [Weight('ma', SPY, Decimal('0.90')), Weight('ma', QQQ, Decimal('0.10'))]
OUT = [Weight('ma', SPY, Decimal(0)), Weight('ma', QQQ, Decimal('0.99'))]
FLAT = {SPY: Decimal(100), QQQ: Decimal(100)}


@pytest.mark.parametrize(
    ('weights', 'held', 'expected'),
    [
        (HOLD, {SPY: 90, QQQ: 10}, False),
        (HOLD, {SPY: 95, QQQ: 5}, False),
        (HOLD, {SPY: 85, QQQ: 15}, False),
        (HOLD, {SPY: 96, QQQ: 5}, True),
        (HOLD, {SPY: 84, QQQ: 10}, True),
        (HOLD, {SPY: 90, QQQ: 16}, True),
        (HOLD, {SPY: 90}, True),
        (HOLD, {QQQ: 99}, True),
        (OUT, {QQQ: 94}, False),
        (OUT, {QQQ: 93}, True),
        (OUT, {SPY: 1, QQQ: 98}, True),
        (OUT, {}, True),
    ],
)
def test_holdings_are_rebalanced_beyond_the_band_or_when_the_wrong_ones_are_held(
    weights: list[Weight], held: dict[int, int], *, expected: bool
):
    """Five points off is still inside; one share of what should be gone is not."""
    assert (
        needs_rebalance(
            weights, held, FLAT, capital=Decimal(10_000), band=Decimal('0.05')
        )
        is expected
    )


def priced(spy: int, qqq: int) -> list[Target]:
    """Return the two targets at a price of 100."""
    return [
        Target('ma', SPY, spy, Decimal(100)),
        Target('ma', QQQ, qqq, Decimal(100)),
    ]


def followed(
    fresh: list[Target],
    held: dict[int, int],
    earlier: dict[int, int],
    *,
    partly: frozenset[int] = frozenset(),
    invested: int = 9_900,
) -> dict[int, int]:
    """Return a follow-up's targets with a buffer of 0.5% and a minimum of 100."""
    room = Room(Decimal(invested), FLAT, RATE, Decimal(100))
    goal = follow_up_goal(fresh, fresh, held, earlier, partly_bought=partly)
    return net_targets(within_room(goal, held, room))


def test_a_follow_up_sells_only_what_is_left_and_leaves_a_reached_target_alone():
    """Fresh targets that moved with the price sell nothing and buy nothing back."""
    earlier = {SPY: 41, QQQ: 7}
    assert followed(priced(30, 5), {SPY: 44, QQQ: 7}, earlier) == earlier
    assert followed(priced(30, 5), {SPY: 41, QQQ: 7}, earlier) == earlier
    assert followed(priced(60, 9), {SPY: 41, QQQ: 7}, earlier) == earlier


def test_a_follow_up_buys_up_to_the_fresh_target():
    """Today's price sizes a buy that has not happened, more or fewer than before."""
    assert followed(priced(0, 98), {QQQ: 9}, {SPY: 0, QQQ: 90}) == {SPY: 0, QQQ: 98}
    assert followed(priced(0, 85), {QQQ: 9}, {SPY: 0, QQQ: 90}) == {SPY: 0, QQQ: 85}


def test_a_follow_up_of_a_partial_buy_stops_at_the_earlier_target():
    """The rest is what is bought; fewer when the price has risen."""
    partly = frozenset({QQQ})
    earlier = {SPY: 0, QQQ: 90}
    assert followed(priced(0, 98), {QQQ: 60}, earlier, partly=partly)[QQQ] == 90
    assert followed(priced(0, 85), {QQQ: 60}, earlier, partly=partly)[QQQ] == 85
    assert followed(priced(0, 50), {QQQ: 60}, earlier, partly=partly)[QQQ] == 60


@pytest.mark.parametrize(
    ('invested', 'bought'),
    [(9_905, 9), (9_900, 8), (9_605, 6), (9_102, 1), (9_100, 0), (8_000, 0)],
)
def test_a_follow_up_buys_only_what_the_other_holding_leaves(
    invested: int, bought: int
):
    """90 shares at 100 are held; each share more needs 100.50 of what is left."""
    held = {SPY: 90}
    assert followed(priced(90, 9), held, {SPY: 90, QQQ: 9}, invested=invested) == {
        SPY: 90,
        QQQ: bought,
    }


@pytest.mark.parametrize(
    ('minimum', 'expected'),
    [
        (Decimal(100), {SPY: 89, QQQ: 9}),
        (Decimal(900), {SPY: 89, QQQ: 9}),
        (Decimal(901), {SPY: 80, QQQ: 18}),
    ],
)
def test_an_excess_too_small_to_sell_stays_and_uses_the_room(
    minimum: Decimal, expected: dict[int, int]
):
    """Nine shares too many are worth 900; kept, they leave nine SPY fewer."""
    room = Room(Decimal(9_900), FLAT, RATE, minimum)
    goal = priced(90, 9)
    assert net_targets(within_room(goal, {QQQ: 18}, room)) == expected


def test_a_last_share_is_sold_however_small():
    """What should be gone is never too small to be sent."""
    room = Room(Decimal(9_900), FLAT, RATE, Decimal(1_000))
    assert net_targets(within_room(priced(0, 0), {SPY: 1}, room)) == {SPY: 0, QQQ: 0}


def test_two_buys_share_what_is_left():
    """The second gets what the first leaves."""
    assert followed(priced(90, 9), {}, {SPY: 90, QQQ: 9}, invested=9_400) == {
        SPY: 90,
        QQQ: 3,
    }


@pytest.mark.parametrize(
    ('held', 'reached'),
    [
        ({SPY: 0, QQQ: 90}, True),
        ({QQQ: 90}, True),
        ({QQQ: 89}, False),
        ({QQQ: 91}, False),
        ({SPY: 1, QQQ: 90}, False),
        ({}, False),
    ],
)
def test_targets_are_reached_when_nothing_worth_trading_is_left(
    held: dict[int, int], *, reached: bool
):
    """One share is worth trading at a minimum of 100."""
    targets = priced(0, 90)
    assert is_reached(targets, held, minimum_trade_value=Decimal(100)) is reached


def test_a_difference_below_the_minimum_counts_as_reached_except_a_last_share():
    """It could not be traded, but what should be gone always can."""
    minimum = Decimal(200)
    assert is_reached(priced(0, 90), {QQQ: 89}, minimum_trade_value=minimum)
    assert not is_reached(priced(0, 90), {SPY: 1, QQQ: 90}, minimum_trade_value=minimum)


# Two prices: what is held is worth the current one, and buys count at the higher.


def at(price: int, spy: int, qqq: int) -> list[Target]:
    """Return the two targets at a price."""
    return [Target('ma', key, n, Decimal(price)) for key, n in ((SPY, spy), (QQQ, qqq))]


@pytest.mark.parametrize(
    ('held', 'expected', 'price'),
    [(8, 9, 110), (9, 9, 100), (10, 10, 100), (11, 10, 100), (0, 9, 110)],
)
def test_a_price_in_doubt_limits_buys_and_sells_nothing(
    held: int, expected: int, price: int
):
    """Ten shares by the current price, nine by the doubted one."""
    goal = weekly_goal(at(100, 0, 10), at(110, 0, 9), {QQQ: held})

    assert (goal[1].quantity, goal[1].price) == (expected, price)


def test_a_follow_up_buys_at_the_higher_price_and_sells_at_the_current_one():
    """The price goes with the target, so the pre-trade checks use the same."""
    goal = follow_up_goal(
        at(100, 5, 10),
        at(110, 5, 9),
        {SPY: 7, QQQ: 2},
        {SPY: 6, QQQ: 10},
        partly_bought=frozenset(),
    )

    assert [(item.quantity, item.price) for item in goal] == [(6, 100), (9, 110)]


def test_what_is_held_uses_the_room_at_the_higher_price():
    """Ten held at 110 instead of 100 leave two shares fewer to buy."""
    goal = [
        Target('ma', SPY, 90, Decimal(100)),
        Target('ma', QQQ, 10, Decimal(100)),
    ]
    for doubted, bought in ((100, 88), (120, 86)):
        room = Room(
            Decimal(9_900), {SPY: Decimal(100), QQQ: Decimal(doubted)}, RATE, Decimal(0)
        )
        assert net_targets(within_room(goal, {QQQ: 10}, room)) == {
            SPY: bought,
            QQQ: 10,
        }
