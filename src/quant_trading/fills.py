"""Merge an order's fills from every source into one set (design section 4.1).

The API, the Flex query and the ledger can each hold the same execution, and
IB sends a correction as the same execution again under an execution id that
differs only after its final period. Recovery counts each execution once, in
its highest revision. ib_async keeps every revision and adds them all up, so
its sum is not used.
"""

from dataclasses import dataclass
lazy from collections.abc import Iterable

lazy from quant_trading.ledger import Fill


class FillConflictError(ValueError):
    """Fills that contradict each other; the order goes to owner resolution."""


@dataclass(frozen=True, slots=True)
class ExecutionId:
    """An execution id split at its final period."""

    execution: str
    """What every revision of one execution shares."""
    revision: int


def split_execution_id(execution_id: str) -> ExecutionId:
    """Split an execution id into the execution and its revision number.

    The part after the final period must be digits, as in
    `0000e0d5.6596b4c1.01.01`. An id of another shape is refused rather
    than guessed at: counting a correction as a second fill would overstate
    the position.
    """
    execution, period, revision = execution_id.rpartition('.')
    if not (period and execution and revision.isascii() and revision.isdigit()):
        message = f'execution id {execution_id!r} does not end in a period and a number'
        raise FillConflictError(message)
    return ExecutionId(execution, int(revision))


def _same_record(one: Fill, other: Fill) -> bool:
    """Tell whether two fills are one record, whichever source each came from."""
    return (one.client_order_id, one.contract_id, one.quantity, one.price, one.at) == (
        other.client_order_id,
        other.contract_id,
        other.quantity,
        other.price,
        other.at,
    )


def _add(revisions: dict[int, Fill], revision: int, fill: Fill) -> None:
    """Add one fill to the revisions of its execution, refusing a contradiction."""
    twin = revisions.get(revision)
    if twin is not None:
        if not _same_record(twin, fill):
            message = (
                f'execution {fill.execution_id} arrived twice with different contents'
            )
            raise FillConflictError(message)
        return
    for other in revisions.values():
        if (other.client_order_id, other.contract_id, other.quantity) != (
            fill.client_order_id,
            fill.contract_id,
            fill.quantity,
        ):
            message = (
                f'executions {other.execution_id} and {fill.execution_id} differ in '
                'order, contract or shares, so one is not a correction of the other'
            )
            raise FillConflictError(message)
    revisions[revision] = fill


def merge_fills(fills: Iterable[Fill]) -> list[Fill]:
    """Return each execution once, in its highest revision, oldest first.

    `fills` holds everything known about the orders concerned: the ledger's
    stored fills and what the API and the Flex query returned. The same
    record from two sources counts once, under the source seen first. A
    correction keeps the order, the contract and the shares of the
    execution it corrects; revisions that differ in any of them, and one
    execution id with two contents, raise `FillConflictError`. The result
    does not depend on the order the fills are given in, except for which
    source a twice-seen record is credited to.
    """
    executions: dict[str, dict[int, Fill]] = {}
    for fill in fills:
        parts = split_execution_id(fill.execution_id)
        _add(executions.setdefault(parts.execution, {}), parts.revision, fill)
    latest = [revisions[max(revisions)] for revisions in executions.values()]
    return sorted(latest, key=lambda fill: (fill.at, fill.execution_id))


def merged_quantity(fills: Iterable[Fill], client_order_id: str) -> int:
    """Return the shares one order has filled, each execution counted once.

    Fills of other orders are merged and checked too, and left out of the sum.
    """
    return sum(
        fill.quantity
        for fill in merge_fills(fills)
        if fill.client_order_id == client_order_id
    )
