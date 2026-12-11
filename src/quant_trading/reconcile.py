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
lazy from collections.abc import Iterable, Mapping

from quant_trading.fills import merge_fills, split_execution_id
from quant_trading.orders import Side
lazy from quant_trading.ledger import Adjustment, Fill, OrderRecord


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
    ledger: tuple[int, Decimal] | None
    """The ledger's shares and price, or None if the ledger has no such fill."""
    flex: tuple[int, Decimal] | None
    """The Flex query's shares and price, or None if it shows no such trade."""


def ledger_positions(
    orders: Iterable[OrderRecord], adjustments: Iterable[Adjustment]
) -> dict[int, int]:
    """Return the shares per instrument that an account's ledger implies.

    Each order adds its filled quantity, bought or sold, and each adjustment
    event adds its share change. Instruments that come out at zero are left
    out. The filled quantity is the order row's, which recovery or an owner
    resolution settled; the stored fills are evidence for it and are not
    summed here.
    """
    shares: Counter[int] = Counter()
    for record in orders:
        sign = 1 if record.order.side is Side.BUY else -1
        shares[record.order.contract_id] += sign * record.filled_quantity
    for adjustment in adjustments:
        if adjustment.contract_id is not None and adjustment.quantity is not None:
            shares[adjustment.contract_id] += adjustment.quantity
    return {contract_id: held for contract_id, held in sorted(shares.items()) if held}


def position_differences(
    ledger: Mapping[int, int], ib: Mapping[int, int]
) -> list[PositionDifference]:
    """Return the instruments on which the ledger and IB disagree, by contract id.

    An instrument that one side does not list counts as zero shares there.
    The program has its own account (O3), so every position at IB should be
    in the ledger, and a short position at either side is a difference like
    any other.
    """
    return [
        PositionDifference(
            contract_id, ledger.get(contract_id, 0), ib.get(contract_id, 0)
        )
        for contract_id in sorted(ledger.keys() | ib.keys())
        if ledger.get(contract_id, 0) != ib.get(contract_id, 0)
    ]


def cash_is_a_difference(cash: Decimal) -> bool:
    """Tell whether IB's cash balance is a reconciliation difference: it is below zero."""
    if type(cash) is not Decimal or not cash.is_finite():
        message = f'cash must be a finite Decimal, got {cash!r}'
        raise TypeError(message)
    return cash < 0


def _latest(fills: Iterable[Fill]) -> dict[str, tuple[int, Decimal]]:
    """Return the shares and price of each execution in its highest revision."""
    return {
        split_execution_id(fill.execution_id).execution: (fill.quantity, fill.price)
        for fill in merge_fills(fills)
    }


def fill_differences(
    ledger: Iterable[Fill], flex: Iterable[Fill]
) -> list[FillDifference]:
    """Compare a batch's stored fills with the Flex query's trades, in quantity and price.

    Each side is merged first, and executions are matched without their
    revision, so a correction that only Flex shows is compared with the
    execution it corrects. An execution that only one side shows is a
    difference, and so is one whose shares or price differ. A difference
    carries the execution id without its revision.
    """
    ours, theirs = _latest(ledger), _latest(flex)
    return [
        FillDifference(execution, ours.get(execution), theirs.get(execution))
        for execution in sorted(ours.keys() | theirs.keys())
        if ours.get(execution) != theirs.get(execution)
    ]
