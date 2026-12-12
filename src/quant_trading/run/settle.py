"""Step a of a run: settle what earlier runs left (design sections 4.1 and 4.7).

Recovery brings every unfinished order in line with IB's records, the
batches of ended runs are stopped, positions and cash are reconciled and the
finished batches are closed. The API covers a fill session on its day; the
Flex report covers it from the next day and is read only when an order or a
closed batch needs it (design section 4.10).
"""

from dataclasses import dataclass
from datetime import timedelta
lazy from datetime import date, datetime

from quant_trading.broker.flex import REPORT_ZONE, FlexError
from quant_trading.common.records import Fill
from quant_trading.ledger.reconcile import (
    cash_is_a_difference,
    fill_differences,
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
lazy from quant_trading.broker.flex import FlexReport, FlexSource, FlexTrade
lazy from quant_trading.broker.port import Broker, BrokerExecution, BrokerOrder
lazy from quant_trading.ledger.reconcile import FillDifference
lazy from quant_trading.ledger.store import Ledger, OrderRecord
lazy from quant_trading.orders.planning import Side
lazy from quant_trading.run.schedule import Session

API = 'api'
"""The origin stored with a fill read from the API's executions."""
FLEX = 'flex'
"""The origin stored with a fill read from the Flex report."""
NOTHING_TO_COMPARE = 'nothing to compare'
COMPARED = 'compared'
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
    notes: tuple[str, ...] = ()
    """What the owner should know and that stops nothing."""

    @property
    def clean(self) -> bool:
        """Tell whether the account is free for a new batch."""
        return not (self.needs_owner or self.unfinished or self.differences)


class _OwnerNeededError(Exception):
    """IB's records cannot settle one order."""


class FlexAccess:
    """The Flex report during one settling: read once, and only when needed.

    A report that cannot be read is no report: what needs it waits, and the
    reason is kept for the owner.
    """

    def __init__(self, source: FlexSource, account: str, period_days: int) -> None:
        """Remember where the report comes from; nothing is read yet."""
        self._source = source
        self._account = account
        self.period_days = period_days
        self.problem = ''
        self._asked = False
        self._report: FlexReport | None = None

    def report(self) -> FlexReport | None:
        """Return the account's report, or None when it could not be read."""
        if not self._asked:
            self._asked = True
            try:
                self._report = self._source.report(self._account)
            except FlexError as error:
                self.problem = str(error)
        return self._report

    def may_cover(self, day: date, now: datetime) -> bool:
        """Tell whether a report read now could cover a session at all.

        Not before the day after the session, and not once the session is
        older than the period the owner's query spans.
        """
        today = now.astimezone(REPORT_ZONE).date()
        return today - timedelta(days=self.period_days) <= day < today

    def notes(self) -> tuple[str, ...]:
        """Say that the report was needed and not read, if that is so."""
        if not self.problem:
            return ()
        return (f'the Flex report was not read: {self.problem}',)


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


def _store(ledger: Ledger, record: OrderRecord, fill: Fill, side: Side) -> None:
    """Store one execution of an order, refusing another side or contract."""
    if side != record.order.side:
        message = f'execution {fill.execution_id} is on the other side'
        raise _OwnerNeededError(message)
    # A combo order would fill per leg (section 8.4); the MVP has none.
    if fill.contract_id != record.order.contract_id:
        message = f'execution {fill.execution_id} is in another contract'
        raise _OwnerNeededError(message)
    try:
        ledger.record_fill(fill)
    except LedgerError as error:
        raise _OwnerNeededError(str(error)) from error


def _merged(ledger: Ledger, record: OrderRecord) -> int:
    """Return the merged quantity of an order's stored fills."""
    try:
        return merged_quantity(
            ledger.fills(record.client_order_id), record.client_order_id
        )
    except FillConflictError as error:
        raise _OwnerNeededError(str(error)) from error


def _store_fills(ledger: Ledger, record: OrderRecord, records: IbRecords) -> int:
    """Store the API's executions of one order and return its merged quantity."""
    for execution in records.executions:
        if execution.order_ref != record.client_order_id:
            continue
        fill = Fill(
            execution.execution_id,
            record.client_order_id,
            execution.contract_id,
            execution.quantity,
            execution.price,
            execution.at,
            API,
        )
        _store(ledger, record, fill, execution.side)
    return _merged(ledger, record)


def _flex_fill(trade: FlexTrade) -> Fill:
    """Return a Flex trade as a fill of the order its reference names."""
    return Fill(
        trade.execution_id,
        trade.order_ref,
        trade.contract_id,
        trade.quantity,
        trade.price,
        trade.at,
        FLEX,
    )


def _from_flex(
    ledger: Ledger, record: OrderRecord, session: Session, flex: FlexAccess
) -> int | None:
    """Store the Flex report's trades of one order; None if it does not cover.

    An execution the ledger already holds is not stored again: the API's
    record of it stands, and the comparison of a closed batch looks at the
    two. A trade in the order's instrument on its session that names no
    order could be the order's, so the report cannot settle it.
    """
    report = flex.report()
    if report is None or not report.covers(session.day):
        return None
    if any(
        not trade.order_ref
        and trade.day == session.day
        and trade.contract_id == record.order.contract_id
        for trade in report.trades
    ):
        message = (
            'the Flex report holds a trade in its instrument on its fill '
            'session without an order reference'
        )
        raise _OwnerNeededError(message)
    held = {fill.execution_id for fill in ledger.fills(record.client_order_id)}
    for trade in report.trades:
        if trade.order_ref == record.client_order_id and (
            trade.execution_id not in held
        ):
            _store(ledger, record, _flex_fill(trade), trade.side)
    return _merged(ledger, record)


def _covered_later(
    ledger: Ledger,
    record: OrderRecord,
    session: Session,
    reading: tuple[FlexAccess, datetime],
) -> int | None:
    """Look to the Flex report for an ended order the API does not cover.

    Returns the merged quantity when the report covers the fill session,
    and None while a later report still may. A session older than the
    report's period will never be covered, and the order goes to the owner.
    """
    flex, now = reading
    if flex.may_cover(session.day, now):
        return _from_flex(ledger, record, session, flex)
    if session.day >= now.astimezone(REPORT_ZONE).date():
        return None
    message = (
        f'its fill session is older than the Flex period of {flex.period_days} days'
    )
    raise _OwnerNeededError(message)


def _require_agreement(done: BrokerOrder, merged: int, quantity: int) -> None:
    """Send the order to the owner when Flex adds up to other shares than IB lists.

    IB still lists the completed order, so its filled quantity is known. A
    report that covers the session and shows other shares, or none, must not
    settle the order: the trades may lack their Order Reference.
    """
    said = quantity if done.status == _FILLED else done.filled_quantity
    if said is not None and said != merged:
        message = (
            f'IB lists it with {said} filled and the Flex report adds up to {merged}'
        )
        raise _OwnerNeededError(message)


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
    ledger: Ledger,
    record: OrderRecord,
    records: IbRecords,
    reading: tuple[FlexAccess, datetime],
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
    now = reading[1]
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
    if ended and not (still_open or covered):
        later = _covered_later(ledger, record, session, reading)
        if later is not None and done is not None:
            _require_agreement(done, later, record.order.quantity)
        covered, merged = later is not None, merged if later is None else later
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
    ledger: Ledger,
    record: OrderRecord,
    records: IbRecords,
    reading: tuple[FlexAccess, datetime],
) -> None:
    """Apply the recovery table to one order and record the result."""
    now = reading[1]
    evidence, ids = _evidence(ledger, record, records, reading)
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
    ledger: Ledger,
    account: str,
    records: IbRecords,
    reading: tuple[FlexAccess, datetime],
) -> tuple[list[str], list[str]]:
    """Recover every unfinished order; return those for the owner and those unfinished."""
    needs_owner: list[str] = []
    for record in ledger.unfinished_orders(account):
        try:
            _recover(ledger, record, records, reading)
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


def _described(order: str, difference: FillDifference) -> str:
    """Say what one execution's difference between the ledger and Flex is."""
    if difference.flex is None:
        found = 'is in the ledger and not in the Flex report'
    elif difference.ledger is None:
        found = 'is in the Flex report and not in the ledger'
    else:
        found = 'differs between the ledger and the Flex report'
    return f'order {order}: execution {difference.execution} {found}'


def _flex_differences(
    ledger: Ledger, order: OrderRecord, report: FlexReport
) -> list[str]:
    """Compare one order of a closed batch with the Flex report's trades.

    Stored fills are compared execution by execution, in shares and price.
    An order the owner settled has shares and no fill, so its quantity is
    compared with what the report adds up to.
    """
    name = order.client_order_id
    trades = [trade for trade in report.trades if trade.order_ref == name]
    if any(
        (trade.contract_id, trade.side) != (order.order.contract_id, order.order.side)
        for trade in trades
    ):
        return [f'order {name}: the Flex report shows it in another contract or side']
    theirs = [_flex_fill(trade) for trade in trades]
    stored = ledger.fills(name)
    try:
        differences = fill_differences(stored, theirs) if stored else []
        quantity = merged_quantity(theirs, name)
    except FillConflictError as error:
        return [f'order {name}: {error}']
    lines = [_described(name, difference) for difference in differences]
    if not lines and quantity != order.filled_quantity:
        lines.append(
            f'order {name}: the ledger counts {order.filled_quantity} filled and '
            f'the Flex report {quantity}'
        )
    return lines


def compare_with_flex(
    ledger: Ledger, account: str, flex: FlexAccess, now: datetime
) -> list[str]:
    """Compare the closed batches that owe it with the Flex report.

    A batch is compared once a report covers its fill session; until then
    it keeps owing. What differs is opened as a reconciliation difference,
    and the batch is marked either way, so it is compared once.
    """
    owing = [
        batch
        for batch in ledger.batches_owing_flex(account)
        if flex.may_cover(batch.fill_session, now)
    ]
    report = flex.report() if owing else None
    if report is None:
        return []
    found: list[str] = []
    for batch in owing:
        if not report.covers(batch.fill_session):
            continue
        lines = [
            line
            for order in ledger.orders(batch.batch_id)
            for line in _flex_differences(ledger, order, report)
        ]
        for line in lines:
            ledger.open_difference(account, line, at=now)
        outcome = f'{len(lines)} differences' if lines else COMPARED
        ledger.mark_flex_compared(batch.batch_id, outcome, at=now)
        found += lines
    return found


def settle(
    ledger: Ledger, account: str, broker: Broker, reading: tuple[FlexAccess, datetime]
) -> Settled:
    """Run step a for one account, over an open connection, under the run lock."""
    flex, now = reading
    needs_owner, unfinished = recover(ledger, account, read_records(broker), reading)
    stopped = stop_ended_batches(ledger, account, now)
    if needs_owner or unfinished:
        return Settled(
            tuple(needs_owner), tuple(unfinished), tuple(stopped), (), (), flex.notes()
        )
    differences = reconcile(ledger, account, broker, now)
    closed = close_batches(ledger, account, now)
    differences += compare_with_flex(ledger, account, flex, now)
    return Settled(
        (), (), tuple(stopped), tuple(differences), tuple(closed), flex.notes()
    )
