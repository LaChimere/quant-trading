"""Step a of a run: settle what earlier runs left (design sections 4.1 and 4.7).

Recovery brings every unfinished order in line with IB's records, the
batches of ended runs are stopped, positions and cash are reconciled and the
finished batches are closed. The API covers a fill session on its day; the
Flex report covers it from the next day and is read only when an order or a
closed batch needs it (design section 4.10).
"""

from dataclasses import dataclass
from datetime import timedelta
lazy from collections.abc import Callable
lazy from datetime import date, datetime

from quant_trading.broker.flex import REPORT_ZONE, FlexError
from quant_trading.broker.port import StaleCompletedOrderError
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
from quant_trading.orders.fills import (
    FillConflictError,
    merge_fills,
    merged_quantity,
    split_execution_id,
)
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
lazy from quant_trading.ledger.store import BatchRecord, Ledger, OrderRecord
lazy from quant_trading.orders.planning import Side
lazy from quant_trading.run.lock import RunLock
lazy from quant_trading.run.schedule import Session

API = 'api'
"""The origin stored with a fill read from the API's executions."""
FLEX = 'flex'
"""The origin stored with a fill read from the Flex report."""
NOTHING_TO_COMPARE = 'nothing to compare'
COMPARED = 'compared'
AGREED = 'compared, and the API and Flex agree on'
"""How the outcome begins when executions the API gave were found in Flex alike.

A batch with this outcome is the proof that the owner's query shows the
program's trades under their references (design section 4.10).
"""
_CANCELLED = frozenset({'Cancelled', 'ApiCancelled'})
_FILLED = 'Filled'


CASH_BELOW_ZERO = 'cash at IB is below zero'
"""The difference that only cash at IB can clear (design section 4.1)."""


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
        self.remarks: list[str] = []
        """What the report was not trusted with, for the owner."""
        self._asked = False
        self._report: FlexReport | None = None

    def _period(self, now: datetime) -> tuple[date, date]:
        """Return the inclusive Eastern dates eligible for this settlement."""
        today = now.astimezone(REPORT_ZONE).date()
        return today - timedelta(days=self.period_days), today - timedelta(days=1)

    def report(self, now: datetime) -> FlexReport | None:
        """Return the account's report, or None when it could not be read."""
        if not self._asked:
            self._asked = True
            try:
                self._report = self._source.report(
                    self._account, period=self._period(now)
                )
            except FlexError as error:
                self.problem = str(error)
        return self._report

    def may_cover(self, day: date, now: datetime) -> bool:
        """Tell whether a report read now could cover a session at all.

        Not before the day after the session, and not once the session is
        older than the period the owner's query spans.
        """
        first, last = self._period(now)
        return first <= day <= last

    def notes(self) -> tuple[str, ...]:
        """Say what the report was not trusted with, and that it was not read, if so."""
        notes = list(self.remarks)
        if self.problem:
            notes.append(f'the Flex report was not read: {self.problem}')
        return tuple(notes)


def read_records(broker: Broker) -> IbRecords:
    """Read the open orders, the completed orders and the executions once."""
    return IbRecords(
        tuple(broker.open_orders()),
        tuple(broker.completed_orders()),
        tuple(broker.executions()),
    )


def read_checked_records(
    broker: Broker, lock: RunLock, reconnect: Callable[[], None]
) -> IbRecords:
    """Retry once with a caller that reconnects and verifies the account."""
    try:
        return read_records(broker)
    except StaleCompletedOrderError:
        broker.disconnect()
    lock.confirm()
    reconnect()
    records = read_records(broker)
    lock.confirm()
    return records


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


UNPROVEN = (
    'no earlier Flex report has agreed with the API on a fill of this account, '
    'so this one may not show that shares did not fill'
)


def _unknown_reference(
    ledger: Ledger, account: str, report: FlexReport, day: date, contract_id: int
) -> bool:
    """Tell whether the report holds a trade that could be an order's under another name.

    That is a trade in the instrument on the session whose reference is not
    that of an order the ledger holds for this instrument and this session:
    none at all, an altered one, or that of some other order.
    """
    known = {
        order.client_order_id
        for order in ledger.account_orders(account)
        if order.order.contract_id == contract_id
        and ledger.batch(order.batch_id).fill_session == day
    }
    return any(
        trade.order_ref not in known
        and trade.day == day
        and trade.contract_id == contract_id
        for trade in report.trades
    )


def flex_proof(ledger: Ledger, account: str) -> datetime | None:
    """Return when a Flex report first agreed with the API on a fill of the account.

    Until then nothing shows that the owner's query carries the program's
    trades under their references, and a report without a trade proves
    nothing.
    """
    moments = [
        event.at
        for batch in ledger.batches(account, BatchState.CLOSED)
        for event in ledger.batch_events(batch.batch_id)
        if event.note.startswith(f'flex: {AGREED}')
    ]
    return min(moments, default=None)


def _require_known_references(
    ledger: Ledger, record: OrderRecord, session: Session, report: FlexReport
) -> None:
    """Send the order to the owner when a trade of its session could be its own."""
    account = ledger.batch(record.batch_id).account
    if _unknown_reference(
        ledger, account, report, session.day, record.order.contract_id
    ):
        message = (
            'the Flex report holds a trade in its instrument on its fill '
            "session under a reference that is none of the ledger's orders for them"
        )
        raise _OwnerNeededError(message)


def _from_flex(
    ledger: Ledger,
    record: OrderRecord,
    session: Session,
    reading: tuple[FlexAccess, datetime],
) -> int | None:
    """Store the Flex report's trades of one order; None if it does not settle it.

    An execution the ledger already holds is not stored again: the API's
    record of it stands, and the comparison of a closed batch looks at the
    two. A report that shows all of the order's shares settles it at once.
    One that shows fewer, or none, says that shares did not fill, and is
    believed only once an earlier report has agreed with the API.
    """
    flex, now = reading
    report = flex.report(now)
    if report is None or not report.covers(session.day):
        return None
    _require_known_references(ledger, record, session, report)
    name = record.client_order_id
    if any(
        trade.order_ref == name and trade.day != session.day for trade in report.trades
    ):
        message = (
            'the Flex report holds a trade under its reference on another day '
            'than its fill session'
        )
        raise _OwnerNeededError(message)
    held = {fill.execution_id for fill in ledger.fills(name)}
    for trade in report.trades:
        if trade.order_ref == name and trade.execution_id not in held:
            _store(ledger, record, _flex_fill(trade), trade.side)
    merged = _merged(ledger, record)
    account = ledger.batch(record.batch_id).account
    if merged < record.order.quantity and flex_proof(ledger, account) is None:
        flex.remarks.append(
            f'the Flex report shows {name} with {merged} of '
            f'{record.order.quantity} filled; {UNPROVEN}'
        )
        return None
    return merged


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
        return _from_flex(ledger, record, session, reading)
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


_PERMANENT = 'PERM-'
"""How a venue order id starts when it is IB's permanent id (section 4.1)."""


def _ids(
    record: OrderRecord,
    still_open: list[BrokerOrder],
    completed: list[BrokerOrder],
    executions: list[BrokerExecution],
) -> IbIds | None:
    """Return the ids IB's record gives an order, if it gives any.

    An execution's permanent id is taken when no listed order gives one, so
    that the ledger holds it for the next run: by then IB may show only
    another order's executions under the reference. Its client id is not
    taken: it need not be the one the order was placed under.

    A client id of zero on a completed order means IB did not say: ib_async
    leaves it at zero when the message has no such field. The client id then
    comes from an open row, or is the one the ledger already holds. Without
    any, no ids are stored by this run. A permanent id the ledger holds is
    never replaced by an order id: a read that gives only the order id
    keeps it.
    """
    said = [order.client_id for order in still_open]
    said += [order.client_id for order in completed if order.client_id]
    client_id = said[0] if said else record.client_id
    if client_id is None:
        return None
    listed = still_open + completed
    for order in [*listed, *executions]:
        if order.perm_id:
            return IbIds(client_id, f'{_PERMANENT}{order.perm_id}')
    held = record.venue_order_id or ''
    if held.startswith(_PERMANENT):
        # Stored again as it is, so that the ledger still checks the client id.
        return IbIds(client_id, held)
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
    executions = [
        execution
        for execution in records.executions
        if execution.order_ref == record.client_order_id
    ]
    permanent = {
        row.perm_id for row in [*still_open, *completed, *executions] if row.perm_id
    }
    known = record.venue_order_id or ''
    if known.startswith(_PERMANENT):
        digits = known.removeprefix(_PERMANENT)
        if not digits.isascii() or not digits.isdigit():
            message = 'the ledger holds a permanent id for it that is not a number'
            raise _OwnerNeededError(message)
        permanent.add(int(digits))
    if len(permanent) > 1:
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
        # A report that does not settle the order may still have added fills.
        covered, merged = later is not None, _merged(ledger, record)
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
    return evidence, _ids(record, still_open, completed, executions)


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
        found.append(CASH_BELOW_ZERO)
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


@dataclass(frozen=True, slots=True)
class _Compared:
    """What comparing one order with the Flex report found."""

    lines: list[str]
    """What differs."""
    agreed: int = 0
    """Executions the API gave that the report shows alike; zero when anything differs."""
    short: bool = False
    """The report shows fewer shares than the ledger counts, or lacks an execution."""


def _flex_differences(
    ledger: Ledger, order: OrderRecord, report: FlexReport
) -> _Compared:
    """Compare one order of a closed batch with the Flex report's trades.

    The fills the API gave are compared execution by execution, in shares
    and price; a fill that was itself read from Flex is not compared with
    Flex. Then the order's filled quantity is compared with what the report
    adds up to, which is all there is for an order the owner settled
    without a fill.
    """
    name = order.client_order_id
    trades = [trade for trade in report.trades if trade.order_ref == name]
    if any(
        (trade.contract_id, trade.side) != (order.order.contract_id, order.order.side)
        for trade in trades
    ):
        return _Compared(
            [f'order {name}: the Flex report shows it in another contract or side']
        )
    theirs = [_flex_fill(trade) for trade in trades]
    stored = ledger.fills(name)
    from_api = [fill for fill in stored if fill.origin == API]
    try:
        # An execution counts as read from Flex only when no revision of it
        # came from the API: a correction that recovery stored from a report
        # is still compared with the API's revision that it corrects.
        read_from_flex = {
            split_execution_id(fill.execution_id).execution
            for fill in stored
            if fill.origin != API
        } - {split_execution_id(fill.execution_id).execution for fill in from_api}
        shown = [
            fill
            for fill in theirs
            if split_execution_id(fill.execution_id).execution not in read_from_flex
        ]
        differences = fill_differences(from_api, shown) if from_api else []
        quantity = merged_quantity(theirs, name)
        agreed = len(merge_fills(from_api))
    except FillConflictError as error:
        return _Compared([f'order {name}: {error}'])
    lines = [_described(name, difference) for difference in differences]
    if not lines and quantity != order.filled_quantity:
        lines.append(
            f'order {name}: the ledger counts {order.filled_quantity} filled and '
            f'the Flex report {quantity}'
        )
    short = quantity < order.filled_quantity or any(
        difference.flex is None for difference in differences
    )
    return _Compared(lines, 0 if lines else agreed, short)


def _withheld(
    ledger: Ledger, batch: BatchRecord, report: FlexReport, found: list[_Compared]
) -> str:
    """Say why a batch is not judged by this report, or return an empty text.

    The report is not believed where recovery would not believe it: when it
    holds a trade that could be one of the batch's under another reference,
    and when it shows fewer shares than the ledger before any report has
    agreed with the API. Such a batch keeps owing its comparison.
    """
    if any(
        _unknown_reference(
            ledger, batch.account, report, batch.fill_session, order.order.contract_id
        )
        for order in ledger.orders(batch.batch_id)
    ):
        return (
            'it holds a trade in an instrument of the batch on its fill session '
            "under a reference that is none of the ledger's orders for them"
        )
    names = {order.client_order_id for order in ledger.orders(batch.batch_id)}
    if any(
        trade.order_ref in names and trade.day != batch.fill_session
        for trade in report.trades
    ):
        return (
            "it holds a trade under the reference of one of the batch's orders "
            'on another day than its fill session'
        )
    if any(one.short for one in found) and flex_proof(ledger, batch.account) is None:
        return f'it shows fewer shares than the ledger counts, and {UNPROVEN}'
    return ''


def _compare_batch(
    ledger: Ledger, batch: BatchRecord, report: FlexReport, now: datetime
) -> tuple[list[str], str]:
    """Compare one covered batch, open what differs and mark the batch.

    Returns the differences, and a remark when the batch was left owing
    instead. A difference that is already open is not opened again, so a
    run that ended between opening and marking leaves nothing twice.
    """
    found = [
        _flex_differences(ledger, order, report)
        for order in ledger.orders(batch.batch_id)
    ]
    reason = _withheld(ledger, batch, report, found)
    if reason:
        return [], (
            f'batch {batch.batch_id} was not compared with the Flex report: {reason}'
        )
    lines = [line for one in found for line in one.lines]
    agreed = sum(one.agreed for one in found)
    known = {
        difference.description for difference in ledger.open_differences(batch.account)
    }
    for line in lines:
        if line not in known:
            ledger.open_difference(batch.account, line, at=now)
    if lines:
        outcome = f'{len(lines)} differences'
    else:
        outcome = f'{AGREED} {agreed} executions' if agreed else COMPARED
    ledger.mark_flex_compared(batch.batch_id, outcome, at=now)
    return lines, ''


def compare_with_flex(
    ledger: Ledger, account: str, flex: FlexAccess, now: datetime
) -> list[str]:
    """Compare the closed batches that owe it with the Flex report.

    A batch is compared once a report covers its fill session; until then
    it keeps owing. What differs is opened as a reconciliation difference,
    and the batch is marked either way, so it is compared once.
    """
    every = ledger.batches_owing_flex(account)
    owing = [batch for batch in every if flex.may_cover(batch.fill_session, now)]
    today = now.astimezone(REPORT_ZONE).date()
    late = [
        batch.batch_id
        for batch in every
        if batch.fill_session < today and batch not in owing
    ]
    if late:
        # No report will cover them, and nothing waives the comparison yet.
        flex.remarks.append(
            f'{len(late)} closed batches are older than the Flex period and were '
            f'never compared with a Flex report, the oldest {late[0]}'
        )
    report = flex.report(now) if owing else None
    if report is None:
        return []
    differences: list[str] = []
    for batch in owing:
        if not report.covers(batch.fill_session):
            continue
        lines, remark = _compare_batch(ledger, batch, report, now)
        differences += lines
        if remark:
            flex.remarks.append(remark)
    return differences


def settle(
    ledger: Ledger,
    account: str,
    broker: Broker,
    reading: tuple[FlexAccess, datetime],
    *,
    records: IbRecords | None = None,
) -> Settled:
    """Run step a for one account, over an open connection, under the run lock."""
    flex, now = reading
    if records is None:
        records = read_records(broker)
    needs_owner, unfinished = recover(ledger, account, records, reading)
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
