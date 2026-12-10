"""Turn target positions into orders and apply the pre-trade checks.

Design sections 3 and 4.2. Orders are target positions minus current positions
and open orders. An order that fails a check is left out and listed as blocked.
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
lazy from collections.abc import Mapping


class Side(StrEnum):
    """Direction of an order."""

    BUY = 'buy'
    SELL = 'sell'


@dataclass(frozen=True, slots=True)
class Limits:
    """Pre-trade limits, from versioned configuration. Money is in account currency."""

    instruments: frozenset[int]
    """IB contract ids the program may trade."""
    per_order_cap: Decimal
    """Largest value of a buy or a partial sell."""
    precautionary_limit: Decimal
    """IBKR's own limit on order value; the outer limit, full exits included."""
    max_orders: int
    """Largest number of orders in one batch."""
    minimum_trade_value: Decimal
    """Smallest value of a buy or a partial sell."""
    cash_buffer_rate: Decimal
    """Share of the buy value kept as cash, because buys fill after they are sized."""
    manual_buy_cap: Decimal
    """Largest value of a buy when the owner set the target by hand."""

    def __post_init__(self) -> None:
        """Refuse limits that contradict each other."""
        for name in (
            'per_order_cap',
            'precautionary_limit',
            'minimum_trade_value',
            'cash_buffer_rate',
            'manual_buy_cap',
        ):
            _require_amount(name, getattr(self, name), allow_zero=True)
        _require_count('max_orders', self.max_orders, minimum=1)
        if not self.per_order_cap <= self.precautionary_limit:
            message = 'per_order_cap must not exceed precautionary_limit'
            raise ValueError(message)
        if not self.manual_buy_cap <= self.per_order_cap:
            message = 'manual_buy_cap must not exceed per_order_cap'
            raise ValueError(message)


@dataclass(frozen=True, slots=True)
class Order:
    """One order the batch would send."""

    contract_id: int
    side: Side
    quantity: int
    """Shares; more than zero."""


@dataclass(frozen=True, slots=True)
class BlockedOrder:
    """An order left out of the batch, with every check it failed."""

    order: Order
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OrderPlan:
    """The orders of one batch, sells first, and what was left out."""

    orders: tuple[Order, ...]
    blocked: tuple[BlockedOrder, ...]
    projected_cash: Decimal
    """Cash after the orders fill at the prices given, without the blocked ones."""


def _require_count(name: str, value: object, *, minimum: int) -> None:
    """Reject anything that is not a whole number of at least `minimum`."""
    # A bool is an int in Python, and IB reports share counts as floats.
    if type(value) is not int:
        message = f'{name} must be a whole number, got {value!r}'
        raise TypeError(message)
    if value < minimum:
        message = f'{name} must be at least {minimum}, got {value}'
        raise ValueError(message)


def _require_amount(name: str, value: object, *, allow_zero: bool) -> None:
    """Reject anything that is not a finite, non-negative `Decimal`."""
    # A float would make a comparison with a cap inexact, and NaN passes them all.
    if type(value) is not Decimal:
        message = f'{name} must be a Decimal, got {value!r}'
        raise TypeError(message)
    if not value.is_finite() or value < 0 or (value == 0 and not allow_zero):
        bound = 'zero or more' if allow_zero else 'more than zero'
        message = f'{name} must be finite and {bound}, got {value}'
        raise ValueError(message)


def _check_order(
    order: Order,
    *,
    value: Decimal,
    full_exit: bool,
    target: int,
    position: int,
    limits: Limits,
    manual: bool,
) -> list[str]:
    """Return the checks one order fails, apart from the batch-wide ones."""
    reasons: list[str] = []
    if order.contract_id not in limits.instruments:
        reasons.append("instrument is not on the program's list")
    if target < 0:
        reasons.append(f'target of {target} is negative')
    if order.side == Side.SELL and order.quantity > position:
        reasons.append(
            f'sell of {order.quantity} is larger than the position of {position}'
        )
    if value > limits.precautionary_limit:
        reasons.append(
            f"value {value} exceeds IBKR's precautionary limit "
            f'of {limits.precautionary_limit}'
        )
    if full_exit:
        return reasons

    cap = limits.per_order_cap
    if manual and order.side == Side.BUY:
        cap = limits.manual_buy_cap
    if value > cap:
        reasons.append(f'value {value} exceeds the per-order cap of {cap}')
    if value < limits.minimum_trade_value:
        reasons.append(
            f'value {value} is below the minimum trade value '
            f'of {limits.minimum_trade_value}'
        )
    return reasons


@dataclass(slots=True)
class _Candidate:
    """An order the formula produced, with its value and the checks it fails."""

    order: Order
    value: Decimal
    reasons: list[str]


def _require_flag(name: str, value: object) -> None:
    """Reject a value that is not `True` or `False`, whatever its declared type."""
    if type(value) is not bool:
        message = f'{name} must be True or False, got {value!r}'
        raise TypeError(message)


def _validate_books(
    targets: Mapping[int, int],
    positions: Mapping[int, int],
    open_orders: Mapping[int, int],
) -> None:
    """Refuse share counts that are not whole numbers, short positions and gaps.

    A short position, or sells already working for more than is held, means
    the account is not in a state the program creates. No plan is made on it.
    """
    for name, book in (('target', targets), ('open order', open_orders)):
        for contract_id, shares in book.items():
            if type(shares) is not int:
                message = (
                    f'{name} for {contract_id} must be a whole number, got {shares!r}'
                )
                raise TypeError(message)
    for contract_id, shares in positions.items():
        _require_count(f'position for {contract_id}', shares, minimum=0)
    for contract_id, shares in open_orders.items():
        position = positions.get(contract_id, 0)
        if position + shares < 0:
            message = (
                f'working sells of {-shares} for instrument {contract_id} '
                f'exceed the position of {position}'
            )
            raise ValueError(message)
    for contract_id in (positions.keys() | open_orders.keys()) - targets.keys():
        if positions.get(contract_id, 0) or open_orders.get(contract_id, 0):
            message = (
                f'no target for instrument {contract_id}, which is held or on order'
            )
            raise ValueError(message)


def _candidates(
    targets: Mapping[int, int],
    positions: Mapping[int, int],
    open_orders: Mapping[int, int],
    prices: Mapping[int, Decimal],
    limits: Limits,
    *,
    manual: bool,
) -> list[_Candidate]:
    """Apply the order formula and the per-order checks, instrument by instrument."""
    candidates: list[_Candidate] = []
    for contract_id in sorted(targets):
        target = targets[contract_id]
        position = positions.get(contract_id, 0)
        difference = target - (position + open_orders.get(contract_id, 0))
        if difference == 0:
            continue
        if contract_id not in prices:
            message = f'no price for instrument {contract_id}'
            raise ValueError(message)
        price = prices[contract_id]
        _require_amount(f'price for {contract_id}', price, allow_zero=False)
        side = Side.BUY if difference > 0 else Side.SELL
        order = Order(contract_id, side, abs(difference))
        value = order.quantity * price
        reasons = _check_order(
            order,
            value=value,
            full_exit=side == Side.SELL and target == 0,
            target=target,
            position=position,
            limits=limits,
            manual=manual,
        )
        candidates.append(_Candidate(order, value, reasons))
    return candidates


def _apply_order_count_cap(candidates: list[_Candidate], limits: Limits) -> None:
    """Block every order when the batch has more orders than the cap."""
    passing = [candidate for candidate in candidates if not candidate.reasons]
    if len(passing) <= limits.max_orders:
        return
    reason = (
        f'the batch has {len(passing)} orders, more than the cap of {limits.max_orders}'
    )
    for candidate in passing:
        candidate.reasons.append(reason)


def _apply_cash_check(
    candidates: list[_Candidate], cash: Decimal, limits: Limits
) -> Decimal:
    """Block every buy when cash would not cover them, and return the projected cash."""
    passing = [candidate for candidate in candidates if not candidate.reasons]
    buys = [candidate for candidate in passing if candidate.order.side == Side.BUY]
    sell_value = sum(
        (c.value for c in passing if c.order.side == Side.SELL), Decimal(0)
    )
    buy_value = sum((c.value for c in buys), Decimal(0))
    projected = cash + sell_value - buy_value
    if not buys or projected - buy_value * limits.cash_buffer_rate >= 0:
        return projected
    reason = (
        f'projected cash of {projected} does not cover the buys '
        f'with a buffer of {limits.cash_buffer_rate}'
    )
    for candidate in buys:
        candidate.reasons.append(reason)
    return cash + sell_value


def plan_orders(
    *,
    targets: Mapping[int, int],
    positions: Mapping[int, int],
    open_orders: Mapping[int, int],
    prices: Mapping[int, Decimal],
    cash: Decimal,
    limits: Limits,
    manual: bool = False,
) -> OrderPlan:
    """Compute a batch's orders and apply the pre-trade checks.

    All mappings are keyed by IB contract id. `targets` and `positions` are in
    shares. `open_orders` is the remaining quantity of orders working at IB,
    positive for buys and negative for sells. `prices` are the prices used for
    share counts. `manual` says the owner set the targets by hand.

    Every held instrument and every instrument with an open order needs a
    target, zero to exit it: a missing target must not sell a position by
    accident. A short position, working sells for more than is held, or an
    order for an instrument without a price, is an error and not a blocked
    order.

    A sell with a target of zero is a full exit: with any sells already
    working it takes the position to zero, so the per-order cap and the minimum
    do not apply to it. IBKR's precautionary limit still does.

    A value equal to a cap or to the minimum passes. When the batch has more
    orders than `max_orders`, every order is blocked, because no part of such
    a batch is known to be sound. When cash would not cover the buys with the
    buffer, every buy is blocked and the sells go ahead.
    """
    _require_flag('manual', manual)
    if type(cash) is not Decimal or not cash.is_finite():
        message = f'cash must be a finite Decimal, got {cash!r}'
        raise TypeError(message)
    _validate_books(targets, positions, open_orders)

    candidates = _candidates(
        targets, positions, open_orders, prices, limits, manual=manual
    )
    _apply_order_count_cap(candidates, limits)
    projected = _apply_cash_check(candidates, cash, limits)

    orders = [candidate.order for candidate in candidates if not candidate.reasons]
    orders.sort(key=lambda order: (order.side != Side.SELL, order.contract_id))
    blocked = tuple(
        BlockedOrder(candidate.order, tuple(candidate.reasons))
        for candidate in candidates
        if candidate.reasons
    )
    return OrderPlan(tuple(orders), blocked, projected)
