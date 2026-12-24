"""Turn target weights into target share counts (design sections 3, 4.2 and 8.3).

Two layers are kept apart. A strategy says what share of the capital each
instrument should hold and knows nothing about the account. The capital
layer says how much money that is. The rule here for the capital is the
MVP's and is provisional: the owner chose it to get the system running, not
as the final answer (2026-12-11). Replacing it means replacing
`sizing_capital`; nothing else depends on how the amount was found.
"""

import dataclasses
import decimal
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
lazy from collections.abc import Iterable, Mapping, Set

from quant_trading.common.checks import (
    EXACT,
    MAX_SHARES,
    require_amount,
    require_contract_id,
)
from quant_trading.common.records import Target

_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class Weight:
    """The share of the capital one strategy wants in one instrument."""

    strategy_id: str
    contract_id: int
    weight: Decimal
    """From 0, hold none, to 1, hold the whole capital's worth."""


def sizing_capital(*, configured_cap: Decimal, net_value: Decimal) -> Decimal:
    """Return the capital that target weights are applied to.

    It is the smaller of a cap from the owner's local configuration and the
    account's net value, so gains and losses change the size up to the cap
    and money beyond the cap is left alone as cash. While the cap is the
    smaller, the target is a constant value: shares are sold after a rise
    and bought after a fall. Provisional: see the module's note. A net value
    of zero or less leaves nothing to size from and is refused.
    """
    cap = require_amount('configured_cap', configured_cap, above_zero=True)
    net = require_amount('net_value', net_value, above_zero=True)
    return min(cap, net)


def target_shares(
    weights: Iterable[Weight],
    prices: Mapping[int, Decimal],
    *,
    capital: Decimal,
    cash_buffer_rate: Decimal,
) -> list[Target]:
    """Return each weight as a whole number of shares at its instrument's price.

    The shares are the capital times the weight, divided by the price raised
    by the cash buffer rate, rounded down. The buffer is counted here because
    a buy sized from the whole amount would fail the cash check, which adds
    the same rate to every buy.

    The buy this leads to passes the cash check when one instrument is
    traded, no order is working, and the capital is no more than the cash
    plus the shares held at this same price. It can still be blocked, never
    overspent, when the account's net value was taken at a higher price than
    the one used here, when a sell is working, or when one instrument is
    exchanged for another.

    Each strategy has at most one weight per instrument, and each strategy's
    weights add up to 1 or less. Every weight is checked before any share
    count is made.
    """
    capital = require_amount('capital', capital, above_zero=True)
    rate = require_amount('cash_buffer_rate', cash_buffer_rate, below=_ONE)
    seen: set[tuple[str, int]] = set()
    checked: list[tuple[str, int, Decimal, Decimal]] = []
    for item in weights:
        strategy_id, contract_id = _key(item, seen)
        weight = require_amount(
            f'weight of {strategy_id} in {contract_id}', item.weight, below=Decimal(2)
        )
        if weight > _ONE:
            message = f'the weight of {strategy_id} in {contract_id} is more than 1'
            raise ValueError(message)
        checked.append((strategy_id, contract_id, weight, _price(prices, contract_id)))
    targets: list[Target] = []
    with decimal.localcontext(EXACT):
        totals: dict[str, Decimal] = {}
        for strategy_id, _, weight, _ in checked:
            totals[strategy_id] = totals.get(strategy_id, Decimal(0)) + weight
            if totals[strategy_id] > _ONE:
                message = f'the weights of {strategy_id} add up to more than 1'
                raise ValueError(message)
        for strategy_id, contract_id, weight, price in checked:
            quantity = int((capital * weight) // (price * (_ONE + rate)))
            if quantity > MAX_SHARES:
                message = (
                    f'the target for {contract_id} is {quantity} shares, '
                    f'more than {MAX_SHARES}'
                )
                raise ValueError(message)
            targets.append(Target(strategy_id, contract_id, quantity, price))
    return targets


def needs_rebalance(
    weights: Iterable[Weight],
    held: Mapping[int, int],
    prices: Mapping[int, Decimal],
    *,
    capital: Decimal,
    band: Decimal,
) -> bool:
    """Tell whether the holdings of one strategy are to be brought to its weights.

    They are when an instrument that should be held is not, or one that
    should not be is; and when the value of one, as a share of the capital,
    is off its weight by more than the band. A difference of exactly the
    band is left alone.
    """
    with decimal.localcontext(EXACT):
        for item in weights:
            shares = held.get(item.contract_id, 0)
            if bool(shares) != bool(item.weight):
                return True
            value = shares * _price(prices, item.contract_id)
            if abs(value - item.weight * capital) > band * capital:
                return True
    return False


@dataclass(frozen=True, slots=True)
class Room:
    """What limits the buys of a batch of the rule."""

    invested: Decimal
    """The most that the holdings may be worth after the batch."""
    prices: Mapping[int, Decimal]
    """What a share uses of it: the price it is bought at, or the highest in doubt."""
    cash_buffer_rate: Decimal
    minimum_trade_value: Decimal


def is_reached(
    targets: Iterable[Target], held: Mapping[int, int], *, minimum_trade_value: Decimal
) -> bool:
    """Tell whether the holdings are a batch's targets, or too near them to trade.

    A last share of what should be gone is never too near.
    """
    with decimal.localcontext(EXACT):
        for target in targets:
            off = abs(target.quantity - held.get(target.contract_id, 0))
            exits = target.quantity == 0
            if off and (exits or off * target.price >= minimum_trade_value):
                return False
    return True


def weekly_goal(
    now: Iterable[Target], to_buy: Iterable[Target], held: Mapping[int, int]
) -> list[Target]:
    """Return the weights' targets, sold down to at one price and bought up to at another.

    `now` are the targets at the current prices, and `to_buy` those at the
    prices shares are bought at, which are the same or higher. What is held
    between the two is left alone: a price in doubt limits what is bought
    and sells nothing.
    """
    goal: list[Target] = []
    for current, buying in zip(now, to_buy, strict=True):
        shares = held.get(current.contract_id, 0)
        if shares < buying.quantity:
            goal.append(buying)
        else:
            kept = min(shares, max(current.quantity, buying.quantity))
            goal.append(dataclasses.replace(current, quantity=kept))
    return goal


def follow_up_goal(
    now: Iterable[Target],
    to_buy: Iterable[Target],
    held: Mapping[int, int],
    earlier: Mapping[int, int],
    *,
    partly_bought: Set[int],
) -> list[Target]:
    """Return what is left to reach of an earlier batch's targets.

    `now` and `to_buy` are the weights' targets of `weekly_goal`, and
    `earlier` the targets of that batch, one for each of the same
    instruments. An instrument held beyond its earlier target is sold down
    to it, and one that has reached it is left alone: a price that moved
    since starts no trade. One held below it is bought up to its target of
    today, or to its earlier one when part of it has been bought already.
    """
    goal: list[Target] = []
    for current, buying in zip(now, to_buy, strict=True):
        key = current.contract_id
        shares, before = held.get(key, 0), earlier[key]
        wanted = min(buying.quantity, before) if key in partly_bought else None
        wanted = buying.quantity if wanted is None else wanted
        if shares < before and shares < wanted:
            goal.append(dataclasses.replace(buying, quantity=wanted))
        else:
            goal.append(dataclasses.replace(current, quantity=min(shares, before)))
    return goal


def within_room(
    goal: Iterable[Target], held: Mapping[int, int], room: Room
) -> list[Target]:
    """Return the goal with its buys cut to what the capital leaves for them.

    Whatever stays in the account uses the capital, at the room's prices.
    That is all that is held, except what a sell big enough to be sent
    takes away; the buys then wait for a later batch, which counts again
    what is held by then. A sell or a buy too small to be sent is left out,
    so its target is what is held.
    """
    goal = list(goal)
    minimum = room.minimum_trade_value
    shares = {item.contract_id: held.get(item.contract_id, 0) for item in goal}
    with decimal.localcontext(EXACT):
        for target in goal:
            excess = shares[target.contract_id] - target.quantity
            sent = target.quantity == 0 or excess * target.price >= minimum
            if excess > 0 and sent:
                shares[target.contract_id] = target.quantity
        worth = sum(
            (shares[item.contract_id] * room.prices[item.contract_id] for item in goal),
            Decimal(0),
        )
        for target in goal:
            left = max(Decimal(0), room.invested - worth)
            price = room.prices[target.contract_id]
            fits = int(left // (price * (_ONE + room.cash_buffer_rate)))
            count = min(fits, target.quantity - shares[target.contract_id])
            if count > 0 and count * target.price >= minimum:
                shares[target.contract_id] += count
                worth += count * price
    return [
        dataclasses.replace(target, quantity=shares[target.contract_id])
        for target in goal
    ]


def _key(item: Weight, seen: set[tuple[str, int]]) -> tuple[str, int]:
    """Return a weight's strategy and instrument, refusing a repeat or a wrong kind."""
    if (
        type(item.strategy_id) is not str
        or item.strategy_id.strip() != item.strategy_id
        or not item.strategy_id
    ):
        message = f'strategy_id must be a non-empty string without spaces around it, got {item.strategy_id!r}'
        raise TypeError(message)
    key = (item.strategy_id, require_contract_id('contract_id', item.contract_id))
    if key in seen:
        message = (
            f'{item.strategy_id} has two weights for instrument {item.contract_id}'
        )
        raise ValueError(message)
    seen.add(key)
    return key


def _price(prices: Mapping[int, Decimal], contract_id: int) -> Decimal:
    """Return an instrument's price, refusing a missing or unusable one."""
    if contract_id not in prices:
        message = f'no price for instrument {contract_id}'
        raise ValueError(message)
    return require_amount(
        f'price of {contract_id}', prices[contract_id], above_zero=True
    )


def net_targets(targets: Iterable[Target]) -> dict[int, int]:
    """Add the strategies' targets up to one target per instrument, for the order formula.

    An instrument with a target of zero stays in the result: the order
    formula needs it to sell the position.
    """
    shares: Counter[int] = Counter()
    for target in targets:
        shares[target.contract_id] += target.quantity
    return dict(sorted(shares.items()))
