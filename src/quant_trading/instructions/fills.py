"""Compare today's independent order reports before trusting a share count."""

from dataclasses import asdict, dataclass
from decimal import Decimal
lazy from collections.abc import Iterable
lazy from datetime import date

from quant_trading.instruction_broker.port import FINISHED
from quant_trading.instructions.files import EASTERN
from quant_trading.instructions.journal import RefusalError, check_text, require
from quant_trading.orders.fills import FillConflictError, split_execution_id
lazy from quant_trading.broker.port import BrokerOrder
lazy from quant_trading.instruction_broker.port import Execution, OrderEvent
lazy from quant_trading.instructions.journal import Journal, Row


def _latest_ids(keys: Iterable[str]) -> set[str]:
    """Use the highest numeric suffix for each IB execution, including prior records."""
    latest: dict[str, tuple[int, str]] = {}
    plain: set[str] = set()
    for key in keys:
        try:
            part = split_execution_id(key)
        except FillConflictError:
            # An opaque id has no comparable revision. Keep its exact identity.
            plain.add(key)
            continue
        current = latest.get(part.execution)
        if current is None or part.revision > current[0]:
            latest[part.execution] = (part.revision, key)
    return plain | {key for _, key in latest.values()}


def latest_fills(rows: list[Execution]) -> list[Execution]:
    """Keep duplicate reports of a current revision for consistency checks."""
    current = _latest_ids(fill.execution.execution_id for fill in rows)
    return [fill for fill in rows if fill.execution.execution_id in current]


@dataclass
class Reports:
    """One connection's evidence, before deduplication."""

    completed: list[BrokerOrder]
    fills: list[Execution]
    statuses: tuple[OrderEvent, ...]


def _identity(row: Row, order: Row, perm: int) -> bool:
    return (
        row['perm_id'] == perm
        and perm > 0
        and row['order_ref'] == order['ref']
        and row['contract_id'] == order['contract_id']
        and row['side'] == order['side']
        and row['client_id'] in (0, order['client_id'])
        and row['order_id'] in (0, order['order_id'])
    )


def _terminal(status: str) -> str:
    return 'Cancelled' if status == 'ApiCancelled' else status


def _executions(
    rows: list[Execution], order: Row, perm: int, day: date, account: str
) -> tuple[dict[str, Row], bool]:
    unique: dict[str, Row] = {}
    conflict = False
    for fill in rows:
        item = fill.execution
        if item.order_ref != order['ref'] and (not perm or item.perm_id != perm):
            continue
        key = item.execution_id
        require(check_text(key, account), 'invalid execution id')
        raw = asdict(item)
        conflict |= (
            not _identity(raw, order, perm) or item.at.astimezone(EASTERN).date() != day
        )
        detail = {
            'quantity': item.quantity,
            'cumulative': item.cumulative_quantity,
            'at': item.at.astimezone(EASTERN).isoformat(),
            'price': str(item.price),
        }
        conflict |= unique.setdefault(key, detail) != detail
    return unique, conflict


@dataclass
class _Totals:
    """Only terminal quantities participate in exact comparisons."""

    ends: set[str]
    counts: set[int]
    progress: int = 0
    pending: bool = False
    conflict: bool = False

    def observe(self, status: str, filled: Decimal | int | None) -> None:
        self.pending = status not in FINISHED
        if not self.pending:
            self.ends.add(_terminal(status))
        if filled is None:
            return
        count = int(filled)
        self.conflict |= filled != count or count < self.progress
        if self.pending:
            self.progress = count
        else:
            self.counts.add(count)


def _totals(reports: Reports, order: Row, perm: int, prior: list[Row]) -> _Totals:
    totals = _Totals(set(), set())
    for row in reports.completed:
        if row.order_ref != order['ref'] and (not perm or row.perm_id != perm):
            continue
        totals.conflict |= not _identity(
            asdict(row), order, perm
        ) or row.quantity not in (0, order['shares'])
        totals.observe(row.status, row.filled_quantity)
    for event in reports.statuses:
        same = (event.client_id, event.order_id) == (
            order['client_id'],
            order['order_id'],
        )
        if not perm or not event.status or not (same or event.perm_id == perm):
            continue
        totals.conflict |= not same or event.perm_id != perm
        totals.observe(event.status, event.filled)
    # A new request can replay the same intermediate statuses from the start.
    # Compare earlier progress only with the final evidence of this read.
    totals.progress = max(
        totals.progress, max((row.get('progress', 0) for row in prior), default=0)
    )
    return totals


def _compare_previous(
    journal: Journal,
    ref: str,
    prior: list[Row],
    fills: dict[str, Row],
    ends: set[str],
    counts: set[int],
) -> bool:
    """Check the cumulative sequence across calls and keep only new ids."""
    conflict = False
    known: dict[str, Row] = {}
    for previous in prior:
        conflict |= previous['conflict']
        if previous['terminal']:
            ends.add(previous['terminal'])
        if previous['confirmed'] is not None:
            counts.add(previous['confirmed'])
        known.update(previous['fills'])
    replies = (
        row for row in journal.rows if row['event'] == 'reply' and row['ref'] == ref
    )
    for event in (
        event
        for row in replies
        for event in row['events']
        if event['status'] in FINISHED
    ):
        ends.add(_terminal(event['status']))
        if event['filled'] is not None:
            quantity = Decimal(event['filled'])
            conflict |= quantity != int(quantity)
            counts.add(int(quantity))
    for key in known.keys() & fills.keys():
        conflict |= known[key] != fills.pop(key)
    sequence = known | fills
    current = _latest_ids(sequence)
    for key in sequence.keys() - current:
        fills.pop(key, None)
        del sequence[key]
    count = 0
    for entry in sorted(sequence.values(), key=lambda value: value['cumulative']):
        count += entry['quantity']
        conflict |= entry['cumulative'] != count
    return conflict or (bool(counts) and bool(sequence) and count not in counts)


def evidence(
    journal: Journal, order: Row, reports: Reports, day: date, *, working_perm: int = 0
) -> Row:
    """Count fresh fills only. Compare them with all durable claims for this leg."""
    ref = order['ref']
    perm = journal.permanent(ref) or working_perm
    ids = {row.perm_id for row in reports.completed if row.order_ref == ref}
    ids.update(
        fill.execution.perm_id
        for fill in reports.fills
        if fill.execution.order_ref == ref
    )
    if perm:
        ids.add(perm)
    perm = next(iter(ids), 0)
    fills, bad_fills = _executions(reports.fills, order, perm, day, journal.account)
    prior = records(journal, ref)
    totals = _totals(reports, order, perm, prior)
    ends, counts, conflict = totals.ends, totals.counts, totals.conflict
    if fills:
        counts.add(sum(item['quantity'] for item in fills.values()))
    fresh = bool(counts)
    conflict |= bad_fills or len(ids) > 1
    conflict |= _compare_previous(journal, ref, prior, fills, ends, counts)
    count = next(iter(counts), None)
    conflict |= len(counts) > 1 or len(ends) > 1 or not ends.issubset(FINISHED)
    conflict |= totals.progress > order['shares']
    if ends and count is not None:
        conflict |= count < totals.progress
    if count is not None:
        conflict |= not 0 <= count <= order['shares'] or (
            'Filled' in ends and count != order['shares']
        )
    certain = (
        fresh
        and perm > 0
        and not totals.pending
        and not conflict
        and (bool(ends) or count == order['shares'])
    )
    return {
        'event': 'record',
        'ref': ref,
        'perm_id': perm if len(ids) == 1 else 0,
        'day': day.isoformat(),
        'terminal': next(iter(ends), '') if len(ends) == 1 else '',
        'confirmed': count if certain else None,
        'progress': totals.progress,
        'conflict': conflict,
        'fills': fills,
        'fees': _fees(reports, order, journal),
    }


def _fees(reports: Reports, order: Row, journal: Journal) -> Row:
    known = {
        key: fee
        for row in records(journal, order['ref'])
        for key, fee in row['fees'].items()
    }
    current = _latest_ids(
        [*known, *(fill.execution.execution_id for fill in reports.fills)]
    )
    fees: Row = {}
    for fill in reports.fills:
        key = fill.execution.execution_id
        if (
            key in current
            and fill.execution.order_ref == order['ref']
            and fill.commission_and_fees is not None
        ):
            fee = [str(fill.commission_and_fees), fill.currency]
            if known.get(key) != fee:
                fees[key] = fee
    return fees


def records(journal: Journal, ref: str) -> list[Row]:
    """Read all record commands for this leg, including persistent conflicts."""
    return [
        row for row in journal.rows if row['event'] == 'record' and row['ref'] == ref
    ]


def confirmed(
    journal: Journal, order: Row, reports: Reports, session: date, today: date
) -> int:
    """Use today's reports for a same-day close and recorded evidence overnight."""
    saved = records(journal, order['ref'])
    require(not any(row['conflict'] for row in saved), 'recorded conflict')
    if session == today:
        row = evidence(journal, order, reports, today)
        require(not row['conflict'], 'conflicting fills')
        quantity = row['confirmed']
    else:
        quantities = {
            row['confirmed']
            for row in saved
            if row['day'] == session.isoformat() and row['confirmed'] is not None
        }
        require(len(quantities) == 1, 'missing opening record')
        quantity = quantities.pop()
    if quantity is None or not 0 < quantity <= order['shares']:
        message = 'unconfirmed opening fill'
        raise RefusalError(message)
    return quantity
