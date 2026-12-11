"""Compare the ledger with IB's records (design section 4.1, reconciliation).

Reconciliation runs per account when a run closes a batch. It compares the
positions the ledger implies with IB's positions, and, for a batch that was
closed from API data, its fills with the Flex query's trades at the next
run. Adjustment events count in every comparison. Cash is not reconciled,
with one exception: negative cash at IB is a difference.

Everything here is a pure comparison. Reading IB and recording the
differences belong to the run.
"""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import cast
lazy from collections.abc import Iterable, Mapping

from quant_trading.orders.fills import merge_fills, split_execution_id
from quant_trading.orders.planning import Side
from quant_trading.orders.states import UNFINISHED_ORDER_STATES
lazy from quant_trading.common.records import Fill
lazy from quant_trading.ledger.store import Adjustment, OrderRecord


@dataclass(frozen=True, slots=True)
class PositionDifference:
    """An instrument that the ledger and IB hold in different amounts."""

    contract_id: int
    ledger: int
    ib: int


@dataclass(frozen=True, slots=True)
class FillDifference:
    """An execution that the ledger and the Flex query do not show alike."""

    execution: str
    """The execution id without its revision."""
    ledger: Fill | None
    """The ledger's fill in its highest revision, or None if it has none."""
    flex: Fill | None
    """The Flex query's trade in its highest revision, or None if it shows none."""


def ledger_positions(
    orders: Iterable[OrderRecord], adjustments: Iterable[Adjustment]
) -> dict[int, int]:
    """Return the shares per instrument that an account's ledger implies.

    Each order adds its filled quantity, bought or sold, and each adjustment
    event adds its share change, whether or not it closed a difference.
    Instruments that come out at zero are left out, and an order that was
    never sent adds nothing. The filled quantity is the order row's, which
    recovery or an owner resolution settled; the stored fills are evidence
    for it and are not summed here.

    An order that is not final is refused: its row may lag IB, and a
    difference explained on that footing would be wrong once the row settles.
    When a run closes a batch, every order of the account is final or unsent.
    """
    shares: Counter[int] = Counter()
    for record in orders:
        if record.state in UNFINISHED_ORDER_STATES:
            message = (
                f'order {record.client_order_id} is {record.state}; positions '
                'are compared only when every order is final'
            )
            raise ValueError(message)
        sign = 1 if record.order.side is Side.BUY else -1
        shares[record.order.contract_id] += sign * record.filled_quantity
    for adjustment in adjustments:
        if adjustment.contract_id is not None and adjustment.quantity is not None:
            shares[adjustment.contract_id] += adjustment.quantity
    return {contract_id: held for contract_id, held in sorted(shares.items()) if held}


def _require_positions(name: str, positions: Mapping[object, object]) -> dict[int, int]:
    """Refuse positions whose contract ids or share counts are not whole numbers."""
    checked: dict[int, int] = {}
    for contract_id, held in positions.items():
        if type(contract_id) is not int or type(held) is not int:
            message = (
                f'{name} positions must map whole contract ids to whole shares, '
                f'got {contract_id!r}: {held!r}'
            )
            raise TypeError(message)
        checked[contract_id] = held
    return checked


def position_differences(
    ledger: Mapping[int, int], ib: Mapping[int, int]
) -> list[PositionDifference]:
    """Return the instruments on which the ledger and IB disagree, by contract id.

    An instrument that one side does not list counts as zero shares there.
    The program has its own account (O3), so every position at IB should be
    in the ledger, and a short position at either side is a difference like
    any other. IB reports positions as floats; the caller converts them, and
    a share count that is not a whole number is refused here.
    """
    ours = _require_positions('ledger', cast('Mapping[object, object]', ledger))
    theirs = _require_positions('IB', cast('Mapping[object, object]', ib))
    return [
        PositionDifference(
            contract_id, ours.get(contract_id, 0), theirs.get(contract_id, 0)
        )
        for contract_id in sorted(ours.keys() | theirs.keys())
        if ours.get(contract_id, 0) != theirs.get(contract_id, 0)
    ]


def cash_is_a_difference(cash: Decimal) -> bool:
    """Tell whether IB's cash balance is a reconciliation difference: it is below zero."""
    if type(cash) is not Decimal or not cash.is_finite():
        message = f'cash must be a finite Decimal, got {cash!r}'
        raise TypeError(message)
    return cash < 0


def _latest(fills: Iterable[Fill]) -> dict[str, Fill]:
    """Return each execution in its highest revision, by its id without the revision."""
    return {
        split_execution_id(fill.execution_id).execution: fill
        for fill in merge_fills(fills)
    }


def _compared(fill: Fill | None) -> tuple[str, int, int, Decimal] | None:
    """Return what the comparison looks at in a fill."""
    if fill is None:
        return None
    return fill.client_order_id, fill.contract_id, fill.quantity, fill.price


def fill_differences(
    from_api: Iterable[Fill], flex: Iterable[Fill]
) -> list[FillDifference]:
    """Compare the API fills a batch was closed on with the Flex query's trades.

    `from_api` must hold only fills that came from the API. The ledger
    also stores fills that recovery read from Flex; passing those would
    compare Flex with itself and find nothing. The caller selects them.

    Each side is merged first, and executions are matched without their
    revision, so a correction that only Flex shows is compared with the
    execution it corrects. An execution that only one side shows is a
    difference, and so is one whose order, contract, shares or price
    differ. Prices are compared as exact numbers and time is not compared.
    Fills that contradict each other on one side raise `FillConflictError`.
    """
    ours, theirs = _latest(from_api), _latest(flex)
    return [
        FillDifference(execution, ours.get(execution), theirs.get(execution))
        for execution in sorted(ours.keys() | theirs.keys())
        if _compared(ours.get(execution)) != _compared(theirs.get(execution))
    ]
