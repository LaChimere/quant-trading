"""Step a of a run: settle what earlier runs left (design sections 4.1 and 4.7).

Recovery brings every unfinished order in line with IB's records, the
batches of ended runs are stopped, positions and cash are reconciled and the
finished batches are closed. The Flex query is not read yet, so the only
source that can cover a fill session is the API (design section 4.8).
"""

from dataclasses import dataclass
lazy from datetime import datetime

from quant_trading.common.records import Fill
from quant_trading.ledger.reconcile import (
    cash_is_a_difference,
    ledger_positions,
    position_differences,
)
from quant_trading.ledger.store import (
    IbIds,
    LedgerError,
    OrderUpdate,
    TimeInForce,
)
from quant_trading.orders.fills import FillConflictError, merged_quantity
from quant_trading.orders.recovery import (
    IbEvidence,
    OrderFacts,
    OwnerResolutionNeeded,
    recover_order,
)
from quant_trading.orders.states import (
    BatchState,
    InvalidTransitionError,
    Source,
)
from quant_trading.run.schedule import CalendarRangeError, exchange_sessions
lazy from quant_trading.broker.port import Broker, BrokerExecution, BrokerOrder
lazy from quant_trading.ledger.store import Ledger, OrderRecord
lazy from quant_trading.run.schedule import Session

API = 'api'
"""The origin stored with a fill read from the API's executions."""
NOTHING_TO_COMPARE = 'nothing to compare'
_CANCELLED = frozenset({'Cancelled', 'ApiCancelled'})
_FILLED = 'Filled'


@dataclass(frozen=True, slots=True)
class IbRecords:
    """One reading of IB's order records for the account."""

    open_orders: tuple[BrokerOrder, ...]
    completed_orders: tuple[BrokerOrder, ...]
    executions: tuple[BrokerExecution, ...]


@dataclass(frozen=True, slots=True)
class Settled:
    """What step a found and did."""

    needs_owner: tuple[str, ...]
    """Orders IB's records cannot settle, each with the reason."""
    unfinished: tuple[str, ...]
    """Orders that are still not final, each with its state."""
    stopped_batches: tuple[str, ...]
    differences: tuple[str, ...]
    """The account's open reconciliation differences, old and new."""
    closed_batches: tuple[str, ...]

    @property
    def clean(self) -> bool:
        """Tell whether the account is free for a new batch."""
        return not (self.needs_owner or self.unfinished or self.differences)


class _OwnerNeededError(Exception):
    """IB's records cannot settle one order."""


def read_records(broker: Broker) -> IbRecords:
    """Read the open orders, the completed orders and the executions once."""
    return IbRecords(
        tuple(broker.open_orders()),
        tuple(broker.completed_orders()),
        tuple(broker.executions()),
    )


def _session(ledger: Ledger, record: OrderRecord) -> Session:
    """Return the fill session of an order's batch, from the exchange's calendar."""
    day = ledger.batch(record.batch_id).fill_session
    try:
        sessions = exchange_sessions(day, day)
    except CalendarRangeError as error:
        raise _OwnerNeededError(str(error)) from error
    if not sessions:
        message = f'its fill session {day} is not a session of the calendar'
        raise _OwnerNeededError(message)
    return sessions[0]


def _ended(record: OrderRecord, session: Session, now: datetime) -> bool:
    """Tell whether an order can no longer fill: its time in force has ended."""
    opening = record.terms.time_in_force is TimeInForce.OPENING_AUCTION
    return now >= (session.opens if opening else session.closes)


def can_still_fill(
    ledger: Ledger, record: OrderRecord, records: IbRecords, now: datetime
) -> str:
    """Say why an order may still fill at IB, or return an empty text.

    It may while IB lists an order under its reference as open, and while
    its time in force has not ended: an order IB does not list yet may be
    on its way there. An order whose fill session the calendar does not
    know cannot be judged by time, and that is a reason too.
    """
    if any(order.order_ref == record.client_order_id for order in records.open_orders):
        return 'IB lists it as open'
    try:
        session = _session(ledger, record)
    except _OwnerNeededError as error:
        return f'{error}, so the end of its time in force is not known'
    if not _ended(record, session, now):
        return 'its time in force has not ended'
    return ''


def _listed(
    record: OrderRecord, orders: tuple[BrokerOrder, ...], *, completed: bool
) -> list[BrokerOrder]:
    """Return IB's orders that carry one order's reference, checked against it."""
    mine = [order for order in orders if order.order_ref == record.client_order_id]
    for order in mine:
        if (order.contract_id, order.side) != (
            record.order.contract_id,
            record.order.side,
        ):
            message = 'IB lists it with another contract or side'
            raise _OwnerNeededError(message)
        # IB may report a quantity of zero on a completed order (section 4.8).
        if order.quantity != record.order.quantity and (
            not completed or order.quantity
        ):
            message = 'IB lists it with another quantity'
            raise _OwnerNeededError(message)
    return mine


def _store_fills(ledger: Ledger, record: OrderRecord, records: IbRecords) -> int:
    """Store the API's executions of one order and return its merged quantity."""
    for execution in records.executions:
        if execution.order_ref != record.client_order_id:
            continue
        if execution.side != record.order.side:
            message = f'execution {execution.execution_id} is on the other side'
            raise _OwnerNeededError(message)
        # A combo order would fill per leg (section 8.4); the MVP has none.
        if execution.contract_id != record.order.contract_id:
            message = f'execution {execution.execution_id} is in another contract'
            raise _OwnerNeededError(message)
        fill = Fill(
            execution.execution_id,
            record.client_order_id,
            execution.contract_id,
            execution.quantity,
            execution.price,
            execution.at,
            API,
        )
        try:
            ledger.record_fill(fill)
        except LedgerError as error:
            raise _OwnerNeededError(str(error)) from error
    try:
        return merged_quantity(
            ledger.fills(record.client_order_id), record.client_order_id
        )
    except FillConflictError as error:
        raise _OwnerNeededError(str(error)) from error


def _ids(
    record: OrderRecord, still_open: list[BrokerOrder], completed: list[BrokerOrder]
) -> IbIds | None:
    """Return the ids IB's record gives an order, if it gives any.

    A client id of zero on a completed order means IB did not say: ib_async
    leaves it at zero when the message has no such field. The client id then
    comes from an open row, or is the one the ledger already holds. Without
    any, no ids are stored by this run.
    """
    said = [order.client_id for order in still_open]
    said += [order.client_id for order in completed if order.client_id]
    client_id = said[0] if said else record.client_id
    if client_id is None:
        return None
    listed = still_open + completed
    for order in listed:
        if order.perm_id:
            return IbIds(client_id, f'PERM-{order.perm_id}')
    for order in listed:
        if order.order_id:
            return IbIds(client_id, str(order.order_id))
    return None


def _evidence(
    ledger: Ledger, record: OrderRecord, records: IbRecords, now: datetime
) -> tuple[IbEvidence, IbIds | None]:
    """Build what IB's records show about one unfinished order."""
    still_open = _listed(record, records.open_orders, completed=False)
    completed = _listed(record, records.completed_orders, completed=True)
    if len({order.perm_id for order in still_open + completed if order.perm_id}) > 1:
        message = 'IB holds more than one permanent id under its reference'
        raise _OwnerNeededError(message)
    if len(completed) > 1:
        message = 'IB lists it as completed more than once'
        raise _OwnerNeededError(message)
    session = _session(ledger, record)
    merged = _store_fills(ledger, record, records)
    done = completed[0] if completed else None
    ended = _ended(record, session, now)
    # The API covers the session while IB lists the completed order and the
    # merged fills add up to the filled quantity IB reports for it. An order
    # IB calls filled must also have all its shares in the merge: IB is said
    # to report a zero quantity on some filled orders (section 4.8, reading 6),
    # and such a record must not settle the order as unfilled.
    covered = (
        done is not None
        and done.filled_quantity == merged
        and (done.status != _FILLED or merged == record.order.quantity)
    )
    evidence = IbEvidence(
        listed_open=bool(still_open),
        # IB's completion time is not read yet, so only a cancel that this
        # run sees before the fill session opens is known to be before it.
        cancelled_before_fill_session=done is not None
        and done.status in _CANCELLED
        and now < session.opens,
        time_in_force_ended=ended,
        fill_session_covered=covered,
        merged_fill_quantity=merged,
    )
    return evidence, _ids(record, still_open, completed)


def _recover(
    ledger: Ledger, record: OrderRecord, records: IbRecords, now: datetime
) -> None:
    """Apply the recovery table to one order and record the result."""
    evidence, ids = _evidence(ledger, record, records, now)
    facts = OrderFacts(
        quantity=record.order.quantity,
        recorded_fill_quantity=record.filled_quantity,
        cancel_recorded=record.cancel_requested_at is not None,
    )
    result = recover_order(facts, evidence)
    if isinstance(result, OwnerResolutionNeeded):
        raise _OwnerNeededError(result.reason)
    update = OrderUpdate(
        result.state, result.filled_quantity, Source.IB_RECORD, ids=ids
    )
    try:
        ledger.set_order_state(record.client_order_id, update, at=now)
    except (LedgerError, InvalidTransitionError) as error:
        raise _OwnerNeededError(str(error)) from error


def recover(
    ledger: Ledger, account: str, records: IbRecords, now: datetime
) -> tuple[list[str], list[str]]:
    """Recover every unfinished order; return those for the owner and those unfinished."""
    needs_owner: list[str] = []
    for record in ledger.unfinished_orders(account):
        try:
            _recover(ledger, record, records, now)
        except _OwnerNeededError as error:
            needs_owner.append(f'{record.client_order_id}: {error}')
    named = {line.partition(':')[0] for line in needs_owner}
    unfinished = [
        f'{record.client_order_id} is {record.state}'
        for record in ledger.unfinished_orders(account)
        if record.client_order_id not in named
    ]
    return needs_owner, unfinished


def stop_ended_batches(ledger: Ledger, account: str, now: datetime) -> list[str]:
    """Stop the prepared and approved batches that an ended run left behind.

    The caller holds the account's run lock, so no run that prepared one of
    them is still alive.
    """
    stopped: list[str] = []
    for state in (BatchState.PREPARED, BatchState.APPROVED):
        for batch in ledger.batches(account, state):
            ledger.set_batch_state(
                batch.batch_id,
                BatchState.STOPPED,
                at=now,
                note='its run ended before any order was planned',
            )
            stopped.append(batch.batch_id)
    return stopped


def reconcile(ledger: Ledger, account: str, broker: Broker, now: datetime) -> list[str]:
    """Compare positions and cash with IB and return the open differences.

    A difference that is already open is not recorded again, and nothing
    new is compared until the owner has closed it.
    """
    known = ledger.open_differences(account)
    if known:
        return [difference.description for difference in known]
    held = ledger_positions(ledger.account_orders(account), ledger.adjustments(account))
    found = [
        f'instrument {difference.contract_id}: the ledger holds '
        f'{difference.ledger} and IB holds {difference.ib}'
        for difference in position_differences(held, broker.positions())
    ]
    if cash_is_a_difference(broker.account_summary().cash):
        found.append('cash at IB is below zero')
    for description in found:
        ledger.open_difference(account, description, at=now)
    return found


def close_batches(ledger: Ledger, account: str, now: datetime) -> list[str]:
    """Close the sent batches that are finished.

    A batch in which nothing filled has nothing to compare with the Flex
    query, and that is recorded at once; the others keep owing the
    comparison. Nothing filled means that no order counts a share as filled
    and no fill is stored: shares the owner recorded without a fill are the
    ones the Flex query most needs to confirm.
    """
    closed: list[str] = []
    for batch in ledger.batches(account, BatchState.SENT):
        if not ledger.close_batch(batch.batch_id, at=now):
            continue
        closed.append(batch.batch_id)
        orders = ledger.orders(batch.batch_id)
        if not any(
            order.filled_quantity or ledger.fills(order.client_order_id)
            for order in orders
        ):
            ledger.mark_flex_compared(batch.batch_id, NOTHING_TO_COMPARE, at=now)
    return closed


def settle(ledger: Ledger, account: str, broker: Broker, now: datetime) -> Settled:
    """Run step a for one account, over an open connection, under the run lock."""
    needs_owner, unfinished = recover(ledger, account, read_records(broker), now)
    stopped = stop_ended_batches(ledger, account, now)
    if needs_owner or unfinished:
        return Settled(tuple(needs_owner), tuple(unfinished), tuple(stopped), (), ())
    differences = reconcile(ledger, account, broker, now)
    closed = close_batches(ledger, account, now)
    return Settled((), (), tuple(stopped), tuple(differences), tuple(closed))
