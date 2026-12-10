"""Turn target positions into orders and apply the pre-trade checks.

Design sections 3 and 4.2. Orders are target positions minus current positions
and working orders. An order that fails a check is left out and listed as
blocked. An account or inputs the program should not plan on stop the run.
"""

import dataclasses
import decimal
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import cast
lazy from collections.abc import Mapping

MAX_SHARES = 10**12
"""Largest share count accepted; anything beyond it is an error upstream."""
MAX_CONTRACT_ID = 10**12
"""IB contract ids are far below this."""
MAX_AMOUNT = Decimal('1E+18')
"""Amounts and prices must be below this."""
MAX_DECIMAL_PLACES = 12
"""Amounts, prices and rates may have at most this many decimal places."""

# Within the bounds above every product and sum is exact at this precision.
# `Inexact` is trapped so that a result is never rounded without notice.
_EXACT = decimal.Context(prec=120, traps=[decimal.Inexact, decimal.InvalidOperation])


class PlanningStopError(ValueError):
    """The account is not in a state the program plans on; the run stops.

    The message says what the owner needs to look at.
    """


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
    """A buy or a partial sell must be worth less than this."""
    precautionary_limit: Decimal
    """IBKR's own limit on order value; no order may be worth more, full exits included."""
    max_orders: int
    """Largest number of orders one batch may send."""
    minimum_trade_value: Decimal
    """A buy or a partial sell must be worth at least this."""
    cash_buffer_rate: Decimal
    """Share of the traded value kept as cash, because orders fill after they are sized."""
    manual_buy_cap: Decimal
    """A buy must be worth less than this when the owner set the targets by hand."""

    def __post_init__(self) -> None:
        """Refuse limits that are malformed or contradict each other."""
        _check_limits(self)


@dataclass(frozen=True, slots=True)
class Order:
    """What the batch would send for one instrument."""

    contract_id: int
    side: Side
    quantity: int
    """Shares; more than zero."""

    def __post_init__(self) -> None:
        """Refuse an order that is not one."""
        _require_contract_id('contract_id', self.contract_id)
        if type(self.side) is not Side:
            message = f'side must be a Side, got {_show(self.side)}'
            raise TypeError(message)
        _require_shares('quantity', self.quantity, minimum=1)


@dataclass(frozen=True, slots=True)
class PlannedOrder:
    """An order with the figures it was checked on."""

    order: Order
    price: Decimal
    """The price used for share counts."""
    value: Decimal
    """Quantity times price."""
    full_exit: bool
    """A sell whose target is zero; the per-order cap and the minimum do not apply."""
    target: int
    position: int
    working_buys: int
    working_sells: int
    reasons: tuple[str, ...]
    """Every check the order failed; empty for an order the batch sends."""


@dataclass(frozen=True, slots=True)
class OrderPlan:
    """The orders of one batch and what was left out."""

    orders: tuple[PlannedOrder, ...]
    """Orders to send, sells first, each side by contract id."""
    blocked: tuple[PlannedOrder, ...]
    """Orders left out, by contract id, with their reasons."""
    projected_cash: Decimal
    """Cash once the orders to send and the buys already working have filled.

    At `prices`, without the buffer. Negative when the buys already working
    cost more than the cash and the sells to send bring in.
    """
    cash_shortfall: Decimal
    """How far cash and the sells to send fall short of the buys already working.

    With the buffer; zero when they are covered. A buy to send is never part
    of a shortfall, because it is blocked instead. The program cannot block an
    order that is already working, so it reports the gap for the owner to see.
    """


_PRINTABLE_BITS = 128
_PRINTABLE_LENGTH = 80


def _show(value: object) -> str:
    """Describe a refused value without printing an enormous one."""
    if isinstance(value, int) and value.bit_length() > _PRINTABLE_BITS:
        return f'a whole number of {value.bit_length()} bits'
    try:
        text = repr(value)
    except ValueError:
        # Python refuses to write out a number of several thousand digits.
        return f'a {type(value).__name__} too large to print'
    if len(text) <= _PRINTABLE_LENGTH:
        return text
    return f'{text[: _PRINTABLE_LENGTH - 3]}...'


def _require_contract_id(name: str, value: object) -> int:
    """Return `value` if it is an IB contract id, and refuse anything else."""
    # A bool is an int in Python, and True would pass as contract id 1.
    if type(value) is not int:
        message = (
            f'{name} must hold IB contract ids as whole numbers, got {_show(value)}'
        )
        raise TypeError(message)
    if not 1 <= value < MAX_CONTRACT_ID:
        message = f'{name} must hold IB contract ids from 1 up, got {_show(value)}'
        raise ValueError(message)
    return value


def _require_shares(name: str, value: object, *, minimum: int) -> int:
    """Return `value` if it is a whole number from `minimum` up to the bound."""
    # A bool is an int in Python, and IB reports share counts as floats.
    if type(value) is not int:
        message = f'{name} must be a whole number, got {_show(value)}'
        raise TypeError(message)
    if not minimum <= value <= MAX_SHARES:
        message = (
            f'{name} must be between {minimum} and {MAX_SHARES}, got {_show(value)}'
        )
        raise ValueError(message)
    return value


def _require_amount(
    name: str,
    value: object,
    *,
    above_zero: bool = False,
    below: Decimal = MAX_AMOUNT,
    negative: bool = False,
) -> Decimal:
    """Return `value` if it is a finite `Decimal` within the bounds.

    Only operations that ignore the decimal context are used, so the caller's
    precision and traps cannot change the answer.
    """
    # A float would make a comparison with a cap inexact, and NaN passes them all.
    if type(value) is not Decimal:
        message = f'{name} must be a Decimal, got {_show(value)}'
        raise TypeError(message)
    exponent = value.as_tuple().exponent
    if not value.is_finite() or not isinstance(exponent, int):
        message = f'{name} must be finite, got {_show(value)}'
        raise ValueError(message)
    if exponent < -MAX_DECIMAL_PLACES or value.adjusted() >= MAX_AMOUNT.adjusted():
        message = (
            f'{name} must be below {MAX_AMOUNT:f} with at most '
            f'{MAX_DECIMAL_PLACES} decimal places, got {_show(value)}'
        )
        raise ValueError(message)
    is_negative = value.is_signed() and not value.is_zero()
    if (is_negative and not negative) or (above_zero and value.is_zero()):
        bound = 'more than zero' if above_zero else 'zero or more'
        message = f'{name} must be {bound}, got {value:f}'
        raise ValueError(message)
    if value.copy_abs() >= below:
        message = f'{name} must be below {below:f}, got {value:f}'
        raise ValueError(message)
    return value


def _require_flag(name: str, value: object) -> None:
    """Reject a value that is not `True` or `False`, whatever its declared type."""
    if type(value) is not bool:
        message = f'{name} must be True or False, got {_show(value)}'
        raise TypeError(message)


def _check_limits(limits: Limits) -> None:
    """Refuse limits that are malformed or contradict each other.

    Run when limits are built and again before each plan, because an object
    restored from storage does not pass through its constructor.
    """
    if type(limits.instruments) is not frozenset:
        message = f'instruments must be a frozenset, got {_show(limits.instruments)}'
        raise TypeError(message)
    for contract_id in limits.instruments:
        _require_contract_id('instruments', contract_id)
    for name in (
        'per_order_cap',
        'precautionary_limit',
        'minimum_trade_value',
        'manual_buy_cap',
    ):
        _require_amount(name, getattr(limits, name))
    _require_amount('cash_buffer_rate', limits.cash_buffer_rate, below=Decimal(1))
    _require_shares('max_orders', limits.max_orders, minimum=1)
    # The caps are strict, so a minimum equal to a cap would leave no order able to pass.
    if not (
        limits.minimum_trade_value
        < limits.manual_buy_cap
        <= limits.per_order_cap
        <= limits.precautionary_limit
    ):
        message = (
            'limits must satisfy minimum_trade_value < manual_buy_cap '
            '<= per_order_cap <= precautionary_limit'
        )
        raise ValueError(message)


def _book(name: str, book: object, *, minimum: int) -> dict[int, int]:
    """Copy a mapping of contract id to shares, refusing anything malformed."""
    if not isinstance(book, Mapping):
        message = (
            f'{name} must be a mapping of contract id to shares, got {_show(book)}'
        )
        raise TypeError(message)
    entries = cast('Mapping[object, object]', book)
    return {
        _require_contract_id(name, contract_id): _require_shares(
            f'{name} for {_show(contract_id)}', shares, minimum=minimum
        )
        for contract_id, shares in list(entries.items())
    }


def _price_book(prices: object) -> dict[int, Decimal]:
    """Copy the prices, refusing any that is not a usable price."""
    if not isinstance(prices, Mapping):
        message = (
            f'prices must be a mapping of contract id to price, got {_show(prices)}'
        )
        raise TypeError(message)
    entries = cast('Mapping[object, object]', prices)
    return {
        _require_contract_id('prices', contract_id): _require_amount(
            f'price for {_show(contract_id)}', price, above_zero=True
        )
        for contract_id, price in list(entries.items())
    }


@dataclass(frozen=True, slots=True)
class _Account:
    """The checked inputs of one plan."""

    targets: dict[int, int]
    positions: dict[int, int]
    working_buys: dict[int, int]
    working_sells: dict[int, int]
    prices: dict[int, Decimal]
    cash: Decimal

    def price(self, contract_id: int) -> Decimal:
        """Return the price of an instrument that needs one, or stop the run."""
        if contract_id not in self.prices:
            message = (
                f'no price for instrument {contract_id}, '
                'which has an order or a working buy'
            )
            raise PlanningStopError(message)
        return self.prices[contract_id]

    def working_buy_value(self) -> Decimal:
        """Return what the buys already working cost at the prices given."""
        return sum(
            (
                shares * self.price(contract_id)
                for contract_id, shares in self.working_buys.items()
                if shares
            ),
            Decimal(0),
        )


def _check_account(account: _Account) -> None:
    """Stop the run when the account is not in a state the program creates."""
    if account.cash < 0:
        message = (
            f'cash is {account.cash:f}; negative cash is a reconciliation difference '
            'that the owner clears with a deposit'
        )
        raise PlanningStopError(message)
    held = (
        account.positions.keys()
        | account.working_buys.keys()
        | account.working_sells.keys()
    )
    for contract_id in sorted(held):
        position = account.positions.get(contract_id, 0)
        buys = account.working_buys.get(contract_id, 0)
        sells = account.working_sells.get(contract_id, 0)
        if position < 0:
            message = f'instrument {contract_id} has a short position of {position}'
            raise PlanningStopError(message)
        if sells > position:
            message = (
                f'working sells of {sells} for instrument {contract_id} '
                f'exceed the position of {position}'
            )
            raise PlanningStopError(message)
        # Working sells need a position, so a position or a working buy covers every case.
        if contract_id not in account.targets and (position or buys):
            message = (
                f'no target for instrument {contract_id}, which is held or on order; '
                'give it a target, zero to exit it'
            )
            raise PlanningStopError(message)


def _reasons(planned: PlannedOrder, limits: Limits, *, manual: bool) -> list[str]:
    """Return the per-order checks one order fails."""
    order, value = planned.order, planned.value
    reasons: list[str] = []
    if order.contract_id not in limits.instruments:
        reasons.append("instrument is not on the program's list")
    if planned.target < 0:
        reasons.append(f'target of {planned.target} is negative')
    if (
        order.side == Side.SELL
        and order.quantity + planned.working_sells > planned.position
    ):
        on_order = (
            f'; {planned.working_buys} on order to buy are not held yet'
            if planned.working_buys
            else ''
        )
        reasons.append(
            f'sell of {order.quantity} plus working sells of {planned.working_sells} '
            f'is more than the position of {planned.position}{on_order}'
        )
    if value > limits.precautionary_limit:
        reasons.append(
            f"value {value:f} is more than IBKR's precautionary limit "
            f'of {limits.precautionary_limit:f}'
        )
    if planned.full_exit:
        return reasons

    cap, cap_name = limits.per_order_cap, 'per-order cap'
    if manual and order.side == Side.BUY:
        cap, cap_name = limits.manual_buy_cap, 'manual buy cap'
    if value >= cap:
        reasons.append(f'value {value:f} is not under the {cap_name} of {cap:f}')
    if value < limits.minimum_trade_value:
        reasons.append(
            f'value {value:f} is below the minimum trade value '
            f'of {limits.minimum_trade_value:f}'
        )
    return reasons


@dataclass(slots=True)
class _Candidate:
    """An order the formula produced and the checks it fails so far."""

    planned: PlannedOrder
    reasons: list[str]

    def final(self) -> PlannedOrder:
        """Return the order with its reasons."""
        return dataclasses.replace(self.planned, reasons=tuple(self.reasons))


def _candidates(account: _Account, limits: Limits, *, manual: bool) -> list[_Candidate]:
    """Apply the order formula and the per-order checks, in contract id order."""
    candidates: list[_Candidate] = []
    for contract_id in sorted(account.targets):
        target = account.targets[contract_id]
        position = account.positions.get(contract_id, 0)
        buys = account.working_buys.get(contract_id, 0)
        sells = account.working_sells.get(contract_id, 0)
        difference = target - (position + buys - sells)
        if difference == 0:
            continue
        if abs(difference) > MAX_SHARES:
            message = (
                f'the order for instrument {contract_id} would be for '
                f'{abs(difference)} shares, more than {MAX_SHARES}'
            )
            raise ValueError(message)
        if contract_id not in account.prices and contract_id not in limits.instruments:
            message = (
                f"instrument {contract_id} is not on the program's list and has no "
                f'price, but its target of {target} needs an order'
            )
            raise PlanningStopError(message)
        price = account.price(contract_id)
        side = Side.BUY if difference > 0 else Side.SELL
        order = Order(contract_id, side, abs(difference))
        planned = PlannedOrder(
            order=order,
            price=price,
            value=order.quantity * price,
            full_exit=side == Side.SELL and target == 0,
            target=target,
            position=position,
            working_buys=buys,
            working_sells=sells,
            reasons=(),
        )
        candidates.append(_Candidate(planned, _reasons(planned, limits, manual=manual)))
    return candidates


def _passing(
    candidates: list[_Candidate], side: Side | None = None
) -> list[_Candidate]:
    """Return the candidates no check has blocked, of one side or of both."""
    return [
        candidate
        for candidate in candidates
        if not candidate.reasons and side in (None, candidate.planned.order.side)
    ]


def _value(candidates: list[_Candidate]) -> Decimal:
    """Return the total value of some candidates."""
    return sum((candidate.planned.value for candidate in candidates), Decimal(0))


def _spare(
    cash: Decimal, sells: Decimal, buys: Decimal, working: Decimal, rate: Decimal
) -> Decimal:
    """Return the cash left when buys fill dearer and sells cheaper by the buffer rate."""
    return cash + sells * (1 - rate) - (buys + working) * (1 + rate)


def _apply_cash_check(
    candidates: list[_Candidate], cash: Decimal, working: Decimal, rate: Decimal
) -> None:
    """Block every buy when cash would not cover them.

    Cash must cover the buys, new and already working, with the buffer on
    both legs. Proceeds of sells already working are not counted. Without a
    new buy there is nothing to block.
    """
    buys = _passing(candidates, Side.BUY)
    sells = _value(_passing(candidates, Side.SELL))
    spare = _spare(cash, sells, _value(buys), working, rate)
    if spare >= 0:
        return
    reason = (
        f'cash would be short by {-spare:f} with a buffer of {rate:f} '
        'on the sells that fund the buys and on the buys'
    )
    for candidate in buys:
        candidate.reasons.append(reason)


def _apply_order_count_cap(candidates: list[_Candidate], max_orders: int) -> None:
    """Block every order when the batch would send more than the cap allows."""
    passing = _passing(candidates)
    if len(passing) <= max_orders:
        return
    reason = (
        f'the batch would send {len(passing)} orders, more than the cap of {max_orders}'
    )
    for candidate in passing:
        candidate.reasons.append(reason)


def plan_orders(
    *,
    targets: Mapping[int, int],
    positions: Mapping[int, int],
    working_buys: Mapping[int, int],
    working_sells: Mapping[int, int],
    prices: Mapping[int, Decimal],
    cash: Decimal,
    limits: Limits,
    manual: bool = False,
) -> OrderPlan:
    """Compute a batch's orders and apply the pre-trade checks.

    All mappings are keyed by IB contract id. `targets` and `positions` are in
    shares. `working_buys` and `working_sells` are the remaining shares of
    orders working at IB, each zero or more. `prices` are the prices used for
    share counts. `cash` is IB's cash balance in account currency, never
    buying power or available funds. `manual` says the owner set the targets
    by hand.

    The order for an instrument is its target minus its position and its
    working buys, plus its working sells. A sell whose target is zero is a
    full exit: the per-order cap and the minimum do not apply to it, so they
    never keep the last shares from being sold. The other checks still do.

    Raises `PlanningStopError` when the account is not one the program plans
    on: negative cash; a short position; working sells for more than is
    held; a held or on-order instrument without a target, since a missing
    target must not sell a position by accident; an order or a working buy
    without a price.

    Malformed inputs raise `TypeError` or `ValueError`. Share counts may be
    up to 10^12. Amounts and prices must be `Decimal`, below 10^18, with at
    most 12 decimal places, so a price made from a float is rounded first.
    Within those bounds the arithmetic is exact and does not depend on the
    caller's decimal context. A mapping that fails while it is read raises
    its own error.
    """
    _require_flag('manual', manual)
    if type(limits) is not Limits:
        message = f'limits must be a Limits, got {_show(limits)}'
        raise TypeError(message)
    _check_limits(limits)
    account = _Account(
        targets=_book('targets', targets, minimum=-MAX_SHARES),
        positions=_book('positions', positions, minimum=-MAX_SHARES),
        working_buys=_book('working_buys', working_buys, minimum=0),
        working_sells=_book('working_sells', working_sells, minimum=0),
        prices=_price_book(prices),
        cash=_require_amount('cash', cash, negative=True),
    )
    rate = limits.cash_buffer_rate

    with decimal.localcontext(_EXACT):
        _check_account(account)
        working = account.working_buy_value()
        candidates = _candidates(account, limits, manual=manual)
        _apply_cash_check(candidates, account.cash, working, rate)
        _apply_order_count_cap(candidates, limits.max_orders)

        sells = _value(_passing(candidates, Side.SELL))
        buys = _value(_passing(candidates, Side.BUY))
        projected = account.cash + sells - buys - working
        shortfall = max(Decimal(0), -_spare(account.cash, sells, buys, working, rate))

    # Candidates are in contract id order, and the sort is stable.
    sent = sorted(
        (candidate.final() for candidate in _passing(candidates)),
        key=lambda planned: planned.order.side != Side.SELL,
    )
    blocked = tuple(candidate.final() for candidate in candidates if candidate.reasons)
    return OrderPlan(tuple(sent), blocked, projected, shortfall)
