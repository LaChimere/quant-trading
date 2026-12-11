"""Merge an order's fills from every source into one set (design section 4.1).

The API, the Flex query and the ledger can each hold the same execution, and
IB sends a correction as the same execution again under an execution id that
differs only after its final period. Recovery counts each execution once, in
its highest revision. ib_async keeps every revision and adds them all up, so
its sum is not used.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
lazy from collections.abc import Iterable

lazy from quant_trading.common.records import Fill

_MAX_REVISION_DIGITS = 9


class FillConflictError(ValueError):
    """Fills that contradict each other; the order goes to owner resolution."""

    def __init__(self, message: str, *execution_ids: str) -> None:
        """Remember the execution ids that make up the contradiction."""
        self.execution_ids = execution_ids
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ExecutionId:
    """An execution id split at its final period."""

    execution: str
    """What every revision of one execution shares."""
    revision: int


def split_execution_id(execution_id: str) -> ExecutionId:
    """Split an execution id into the execution and its revision number.

    The id must be printable text without spaces, and the part after its
    final period must be one to nine ASCII digits, as in
    `0000e0d5.6596b4c1.01.01`. An id of another shape is refused rather
    than guessed at: counting a correction as a second fill would overstate
    the position. Leading zeros do not matter: `.01` and `.1` are the same
    revision.
    """
    execution, period, revision = execution_id.rpartition('.')
    well_formed = (
        period
        and execution
        and execution_id.isprintable()
        and not any(character.isspace() for character in execution_id)
        and revision.isascii()
        and revision.isdigit()
        and len(revision) <= _MAX_REVISION_DIGITS
    )
    if not well_formed:
        message = f'execution id {execution_id!r} does not end in a period and a number'
        raise FillConflictError(message, execution_id)
    return ExecutionId(execution, int(revision))


def _is_moment(value: object) -> bool:
    """Tell whether a value is a time with a time zone."""
    return isinstance(value, datetime) and value.utcoffset() is not None


def _require_fill(fill: Fill) -> None:
    """Refuse a fill whose values are not of the kinds the ledger stores.

    Fills read from IB have not passed the ledger's own checks yet.
    """
    usable = (
        type(fill.execution_id) is str
        and type(fill.client_order_id) is str
        and type(fill.contract_id) is int
        and type(fill.quantity) is int
        and fill.quantity > 0
        and type(fill.price) is Decimal
        and fill.price.is_finite()
        and _is_moment(fill.at)
    )
    if not usable:
        message = f'not a usable fill: {fill!r}'
        raise TypeError(message)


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
                f'executions {twin.execution_id} and {fill.execution_id} are one '
                'revision with different contents'
            )
            raise FillConflictError(message, twin.execution_id, fill.execution_id)
        # Keep one of the two by a rule, so the input's order does not matter.
        revisions[revision] = min(twin, fill, key=lambda f: (f.execution_id, f.origin))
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
            raise FillConflictError(message, other.execution_id, fill.execution_id)
    revisions[revision] = fill


def merge_fills(fills: Iterable[Fill]) -> list[Fill]:
    """Return each execution once, in its highest revision, oldest first.

    `fills` holds everything known about the orders concerned: the ledger's
    stored fills and what the API and the Flex query returned. The caller
    gathers them; nothing is read here. The same record from two sources
    counts once. A correction keeps the order, the contract and the shares
    of the execution it corrects; revisions that differ in any of them, and
    one revision with two contents, raise `FillConflictError`, which names
    the execution ids involved. The result does not depend on the order the
    fills are given in.
    """
    executions: dict[str, dict[int, Fill]] = {}
    for fill in fills:
        _require_fill(fill)
        parts = split_execution_id(fill.execution_id)
        _add(executions.setdefault(parts.execution, {}), parts.revision, fill)
    latest = [revisions[max(revisions)] for revisions in executions.values()]
    return sorted(latest, key=lambda fill: (fill.at, fill.execution_id))


def merged_quantity(fills: Iterable[Fill], client_order_id: str) -> int:
    """Return the shares one order has filled, each execution counted once.

    Fills of other orders are merged and checked too, and left out of the
    sum. The sum is over stored and reported fills only: shares that the
    order's row counts as filled without a fill behind them are not in it,
    and recovery then sends the order to owner resolution.
    """
    return sum(
        fill.quantity
        for fill in merge_fills(fills)
        if fill.client_order_id == client_order_id
    )
