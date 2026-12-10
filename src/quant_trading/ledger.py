"""The SQLite ledger of batches, orders, fills and account flags (design 4.1, 4.4, D13).

The ledger is the program's record. IB's is the record of truth, and
recovery brings the ledger in line with it. Every change here is one
transaction that checks the state model first, so a crash leaves either the
old row or the new one. Times are stored as UTC text, prices as decimal text.
"""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Self
lazy from collections.abc import Generator, Sequence
lazy from pathlib import Path

from quant_trading.orders import Order, Side
from quant_trading.states import (
    UNFINISHED_ORDER_STATES,
    BatchState,
    OrderState,
    Source,
    batch_can_close,
    check_batch_transition,
    check_order_transition,
)

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE batch (
    batch_id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    state TEXT NOT NULL,
    manual INTEGER NOT NULL CHECK (manual IN (0, 1)),
    evaluation_day TEXT NOT NULL,
    fill_session TEXT NOT NULL,
    cutoff TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE TABLE batch_event (
    batch_id TEXT NOT NULL REFERENCES batch,
    at TEXT NOT NULL,
    state TEXT NOT NULL,
    note TEXT NOT NULL
) STRICT;
CREATE TABLE "order" (
    client_order_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batch,
    contract_id INTEGER NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    state TEXT NOT NULL,
    filled_quantity INTEGER NOT NULL CHECK (filled_quantity BETWEEN 0 AND quantity),
    client_id INTEGER,
    venue_order_id TEXT,
    cancel_requested_at TEXT
) STRICT;
CREATE TABLE order_event (
    client_order_id TEXT NOT NULL REFERENCES "order",
    at TEXT NOT NULL,
    source TEXT NOT NULL,
    state TEXT NOT NULL,
    filled_quantity INTEGER NOT NULL,
    note TEXT NOT NULL
) STRICT;
CREATE TABLE fill (
    execution_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL REFERENCES "order",
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    price TEXT NOT NULL,
    at TEXT NOT NULL,
    origin TEXT NOT NULL
) STRICT;
CREATE TABLE difference (
    difference_id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    description TEXT NOT NULL,
    closed_at TEXT,
    explanation TEXT
) STRICT;
CREATE TABLE kill_switch_event (
    account TEXT NOT NULL,
    at TEXT NOT NULL,
    is_set INTEGER NOT NULL CHECK (is_set IN (0, 1)),
    reason TEXT NOT NULL
) STRICT;
"""


class LedgerError(ValueError):
    """A change the ledger refuses, or a row it does not hold."""


@dataclass(frozen=True, slots=True)
class NewBatch:
    """What is known about a batch when it is prepared."""

    batch_id: str
    """The program's batch id; each order's IB `orderRef` carries it."""
    account: str
    manual: bool
    """The owner replaced the rule's target (O7)."""
    evaluation_day: date
    fill_session: date
    cutoff: datetime


@dataclass(frozen=True, slots=True)
class OrderUpdate:
    """An order's state and filled quantity, and who reports them."""

    state: OrderState
    filled_quantity: int
    source: Source
    note: str = ''
    """An owner resolution carries its evidence here."""


@dataclass(frozen=True, slots=True)
class BatchRecord:
    """One batch as the ledger holds it."""

    batch_id: str
    account: str
    state: BatchState
    manual: bool
    evaluation_day: date
    fill_session: date
    cutoff: datetime


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """One order as the ledger holds it."""

    client_order_id: str
    batch_id: str
    order: Order
    state: OrderState
    filled_quantity: int
    client_id: int | None
    venue_order_id: str | None
    cancel_requested_at: datetime | None


@dataclass(frozen=True, slots=True)
class Fill:
    """One execution, stored under IB's execution id."""

    execution_id: str
    client_order_id: str
    quantity: int
    price: Decimal
    at: datetime
    origin: str
    """Where the fill was read from, such as the API or the Flex query."""


def _text(name: str, value: object) -> str:
    """Refuse anything that is not a non-empty string."""
    if type(value) is not str or not value.strip():
        message = f'{name} must be a non-empty string, got {value!r}'
        raise TypeError(message)
    return value


def _count(name: str, value: object, *, minimum: int) -> int:
    """Refuse anything that is not a whole number of at least `minimum`."""
    if type(value) is not int:
        message = f'{name} must be a whole number, got {value!r}'
        raise TypeError(message)
    if value < minimum:
        message = f'{name} must be at least {minimum}, got {value}'
        raise ValueError(message)
    return value


def _moment(name: str, value: object) -> str:
    """Return an aware time as UTC text; refuse a time that is not a moment."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        message = f'{name} must be a time with a time zone, got {value!r}'
        raise TypeError(message)
    return value.astimezone(UTC).isoformat(timespec='microseconds')


def _day(name: str, value: object) -> str:
    """Return a date as text; refuse a datetime, which is not a day."""
    if type(value) is not date:
        message = f'{name} must be a date, got {value!r}'
        raise TypeError(message)
    return value.isoformat()


def _flag(name: str, value: object) -> int:
    """Refuse anything that is not `True` or `False`."""
    if type(value) is not bool:
        message = f'{name} must be True or False, got {value!r}'
        raise TypeError(message)
    return int(value)


def _price(value: object) -> str:
    """Return a positive finite price as text."""
    if type(value) is not Decimal or not value.is_finite() or value <= 0:
        message = f'price must be a positive Decimal, got {value!r}'
        raise TypeError(message)
    return str(value)


def _order_records(rows: list[tuple[Any, ...]]) -> list[OrderRecord]:
    """Build order records from rows of the order table."""
    return [
        OrderRecord(
            client_order_id=row[0],
            batch_id=row[1],
            order=Order(row[2], Side(row[3]), row[4]),
            state=OrderState(row[5]),
            filled_quantity=row[6],
            client_id=row[7],
            venue_order_id=row[8],
            cancel_requested_at=(
                None if row[9] is None else datetime.fromisoformat(row[9])
            ),
        )
        for row in rows
    ]


class Ledger:
    """One SQLite ledger file. Use `Ledger.open` and close it when done."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Wrap a connection that `open` has prepared."""
        self._db = connection

    @classmethod
    def open(cls, path: Path | str) -> Self:
        """Open the ledger at `path`, creating its tables in a new file.

        A file written by another schema version is refused; it is never
        changed in place without a migration.
        """
        connection = sqlite3.connect(path, isolation_level=None)
        connection.execute('PRAGMA foreign_keys = ON')
        connection.execute('PRAGMA synchronous = FULL')
        ledger = cls(connection)
        (version,) = connection.execute('PRAGMA user_version').fetchone()
        (tables,) = connection.execute('SELECT count(*) FROM sqlite_schema').fetchone()
        if version == 0 and tables == 0:
            with ledger._transaction():
                for statement in _SCHEMA.split(';'):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        elif version != SCHEMA_VERSION:
            connection.close()
            message = f'the ledger has schema version {version}, not {SCHEMA_VERSION}'
            raise LedgerError(message)
        return ledger

    def close(self) -> None:
        """Close the file."""
        self._db.close()

    @contextmanager
    def _transaction(self) -> Generator[None]:
        """Run the block as one write transaction, undone if it raises."""
        self._db.execute('BEGIN IMMEDIATE')
        try:
            yield
        except BaseException:
            self._db.execute('ROLLBACK')
            raise
        self._db.execute('COMMIT')

    # Batches.

    def account_is_blocked(self, account: str) -> bool:
        """Tell whether the account may not start a new batch.

        It may not while one of its orders is unfinished or one of its
        reconciliation differences is open.
        """
        rows = self._db.execute(
            'SELECT DISTINCT "order".state FROM "order" JOIN batch USING (batch_id) '
            'WHERE account = ?',
            (_text('account', account),),
        ).fetchall()
        unfinished = any(
            OrderState(state) in UNFINISHED_ORDER_STATES for (state,) in rows
        )
        return unfinished or self.has_open_difference(account)

    def create_batch(self, new: NewBatch, *, at: datetime) -> None:
        """Record a new batch as `prepared`.

        Refused while the account is blocked: one unfinished batch per account.
        """
        batch_id, account = new.batch_id, new.account
        evaluation_day, fill_session = new.evaluation_day, new.fill_session
        row = (
            _text('batch_id', batch_id),
            _text('account', account),
            BatchState.PREPARED,
            _flag('manual', new.manual),
            _day('evaluation_day', evaluation_day),
            _day('fill_session', fill_session),
            _moment('cutoff', new.cutoff),
            _moment('at', at),
        )
        if not evaluation_day < fill_session:
            message = 'the fill session must be after the evaluation day'
            raise LedgerError(message)
        with self._transaction():
            if self.account_is_blocked(account):
                message = (
                    f'account {account} has an unfinished order or an open difference'
                )
                raise LedgerError(message)
            if self._db.execute(
                'SELECT 1 FROM batch WHERE batch_id = ?', (batch_id,)
            ).fetchone():
                message = f'batch {batch_id} already exists'
                raise LedgerError(message)
            self._db.execute('INSERT INTO batch VALUES (?, ?, ?, ?, ?, ?, ?, ?)', row)
            self._db.execute(
                'INSERT INTO batch_event VALUES (?, ?, ?, ?)',
                (batch_id, row[-1], BatchState.PREPARED, ''),
            )

    def batch(self, batch_id: str) -> BatchRecord:
        """Return one batch."""
        row = self._db.execute(
            'SELECT batch_id, account, state, manual, evaluation_day, fill_session, '
            'cutoff FROM batch WHERE batch_id = ?',
            (_text('batch_id', batch_id),),
        ).fetchone()
        if row is None:
            message = f'no batch {batch_id}'
            raise LedgerError(message)
        return BatchRecord(
            batch_id=row[0],
            account=row[1],
            state=BatchState(row[2]),
            manual=bool(row[3]),
            evaluation_day=date.fromisoformat(row[4]),
            fill_session=date.fromisoformat(row[5]),
            cutoff=datetime.fromisoformat(row[6]),
        )

    def _set_batch_state(
        self, batch: BatchRecord, new: BatchState, at: str, note: str
    ) -> None:
        """Write a checked batch state change; the caller holds the transaction."""
        check_batch_transition(batch.state, new)
        self._db.execute(
            'UPDATE batch SET state = ? WHERE batch_id = ?', (new, batch.batch_id)
        )
        self._db.execute(
            'INSERT INTO batch_event VALUES (?, ?, ?, ?)',
            (batch.batch_id, at, new, note),
        )

    def set_batch_state(
        self, batch_id: str, new: BatchState, *, at: datetime, note: str = ''
    ) -> None:
        """Move a batch to `approved`, `rejected`, `skipped` or `stopped`.

        `sent` and `closed` have their own methods, because each depends on
        the batch's orders.
        """
        new = BatchState(new)
        if new in {BatchState.SENT, BatchState.CLOSED}:
            message = f'use plan_orders or close_batch to make a batch {new}'
            raise LedgerError(message)
        moment = _moment('at', at)
        with self._transaction():
            self._set_batch_state(self.batch(batch_id), new, moment, note)

    def plan_orders(
        self, batch_id: str, orders: Sequence[tuple[str, Order]], *, at: datetime
    ) -> None:
        """Record an approved batch's orders as `planned` and the batch as `sent`.

        Both happen together or not at all: a batch is `sent` once its orders
        are `planned`, and never without an order. Each order comes with its
        client order id.
        """
        moment = _moment('at', at)
        if not orders:
            message = 'a batch is sent with at least one order'
            raise LedgerError(message)
        rows = [
            (
                _text('client_order_id', client_order_id),
                batch_id,
                order.contract_id,
                Side(order.side),
                _count('quantity', order.quantity, minimum=1),
                OrderState.PLANNED,
            )
            for client_order_id, order in orders
        ]
        with self._transaction():
            batch = self.batch(batch_id)
            if self.account_is_blocked(batch.account):
                message = f'account {batch.account} has an unfinished order or an open difference'
                raise LedgerError(message)
            self._set_batch_state(batch, BatchState.SENT, moment, '')
            try:
                self._db.executemany(
                    'INSERT INTO "order" VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL)',
                    rows,
                )
            except sqlite3.IntegrityError as error:
                message = f'an order of batch {batch_id} cannot be stored: {error}'
                raise LedgerError(message) from error
            self._db.executemany(
                'INSERT INTO order_event VALUES (?, ?, ?, ?, 0, ?)',
                [
                    (row[0], moment, Source.SUBMITTING_RUN, OrderState.PLANNED, '')
                    for row in rows
                ],
            )

    def close_batch(self, batch_id: str, *, at: datetime) -> bool:
        """Close a sent batch if it is finished, and tell whether it was closed.

        It is finished when every order is final and the account has no open
        reconciliation difference.
        """
        moment = _moment('at', at)
        with self._transaction():
            batch = self.batch(batch_id)
            check_batch_transition(batch.state, BatchState.CLOSED)
            states = [record.state for record in self.orders(batch_id)]
            if not batch_can_close(
                states, open_difference=self.has_open_difference(batch.account)
            ):
                return False
            self._set_batch_state(batch, BatchState.CLOSED, moment, '')
            return True

    # Orders.

    def order(self, client_order_id: str) -> OrderRecord:
        """Return one order."""
        rows = self._db.execute(
            'SELECT client_order_id, batch_id, contract_id, side, quantity, state, '
            'filled_quantity, client_id, venue_order_id, cancel_requested_at '
            'FROM "order" WHERE client_order_id = ?',
            (_text('client_order_id', client_order_id),),
        ).fetchall()
        if not rows:
            message = f'no order {client_order_id}'
            raise LedgerError(message)
        return _order_records(rows)[0]

    def orders(self, batch_id: str) -> list[OrderRecord]:
        """Return a batch's orders in the order they were planned."""
        rows = self._db.execute(
            'SELECT client_order_id, batch_id, contract_id, side, quantity, state, '
            'filled_quantity, client_id, venue_order_id, cancel_requested_at '
            'FROM "order" WHERE batch_id = ? ORDER BY rowid',
            (_text('batch_id', batch_id),),
        ).fetchall()
        return _order_records(rows)

    def set_order_state(
        self, client_order_id: str, update: OrderUpdate, *, at: datetime
    ) -> None:
        """Record an order's state and filled quantity, if the state model allows.

        The filled quantity never goes down, is the whole quantity exactly
        when the order is `filled`, and is above zero when it is
        `partially_filled`. An owner resolution needs its evidence in the note.
        """
        new, source = OrderState(update.state), Source(update.source)
        filled_quantity, note = update.filled_quantity, update.note
        moment = _moment('at', at)
        _count('filled_quantity', filled_quantity, minimum=0)
        if source is Source.OWNER and not note.strip():
            message = 'an owner resolution needs its evidence in the note'
            raise LedgerError(message)
        with self._transaction():
            record = self.order(client_order_id)
            check_order_transition(record.state, new, source)
            quantity = record.order.quantity
            if not record.filled_quantity <= filled_quantity <= quantity:
                message = (
                    f'order {client_order_id} has {record.filled_quantity} of '
                    f'{quantity} filled; {filled_quantity} is not possible'
                )
                raise LedgerError(message)
            if (new is OrderState.FILLED) != (filled_quantity == quantity) or (
                new is OrderState.PARTIALLY_FILLED and filled_quantity == 0
            ):
                message = (
                    f'order {client_order_id} cannot be {new} with '
                    f'{filled_quantity} of {quantity} filled'
                )
                raise LedgerError(message)
            self._db.execute(
                'UPDATE "order" SET state = ?, filled_quantity = ? '
                'WHERE client_order_id = ?',
                (new, filled_quantity, client_order_id),
            )
            self._db.execute(
                'INSERT INTO order_event VALUES (?, ?, ?, ?, ?, ?)',
                (client_order_id, moment, source, new, filled_quantity, note),
            )

    def record_ib_ids(
        self, client_order_id: str, *, client_id: int, venue_order_id: str
    ) -> None:
        """Store the client id and the venue order id that came with an acknowledgment.

        The venue order id may be replaced, because IB's order id gives way
        to `PERM-<permId>` once IB assigns one. The client id never changes.
        """
        _count('client_id', client_id, minimum=0)
        _text('venue_order_id', venue_order_id)
        with self._transaction():
            record = self.order(client_order_id)
            if record.client_id not in {None, client_id}:
                message = (
                    f'order {client_order_id} was sent by client id '
                    f'{record.client_id}, not {client_id}'
                )
                raise LedgerError(message)
            self._db.execute(
                'UPDATE "order" SET client_id = ?, venue_order_id = ? '
                'WHERE client_order_id = ?',
                (client_id, venue_order_id, client_order_id),
            )

    def record_cancel_request(self, client_order_id: str, *, at: datetime) -> None:
        """Record that a cancel is about to be sent for an unfinished order.

        It is recorded before sending, which is what later tells `cancelled`
        from `expired`. The first request's time is kept.
        """
        moment = _moment('at', at)
        with self._transaction():
            record = self.order(client_order_id)
            if record.state not in UNFINISHED_ORDER_STATES:
                message = f'order {client_order_id} is already {record.state}'
                raise LedgerError(message)
            self._db.execute(
                'UPDATE "order" SET cancel_requested_at = '
                'coalesce(cancel_requested_at, ?) WHERE client_order_id = ?',
                (moment, client_order_id),
            )

    # Fills.

    def record_fill(self, fill: Fill) -> bool:
        """Store one execution, and tell whether it was new.

        Storing the same execution again changes nothing. The same execution
        id with other contents is refused: IB sends a correction under a new
        execution id.
        """
        row = (
            _text('execution_id', fill.execution_id),
            _text('client_order_id', fill.client_order_id),
            _count('quantity', fill.quantity, minimum=1),
            _price(fill.price),
            _moment('at', fill.at),
            _text('origin', fill.origin),
        )
        with self._transaction():
            self.order(fill.client_order_id)
            stored = self._db.execute(
                'SELECT * FROM fill WHERE execution_id = ?', (fill.execution_id,)
            ).fetchone()
            if stored is None:
                self._db.execute('INSERT INTO fill VALUES (?, ?, ?, ?, ?, ?)', row)
                return True
            if (stored[1], stored[2], Decimal(stored[3]), stored[4]) != (
                row[1],
                row[2],
                fill.price,
                row[4],
            ):
                message = f'execution {fill.execution_id} is stored with other contents'
                raise LedgerError(message)
            return False

    def fills(self, client_order_id: str) -> list[Fill]:
        """Return an order's stored executions, oldest first."""
        rows = self._db.execute(
            'SELECT * FROM fill WHERE client_order_id = ? ORDER BY at, execution_id',
            (_text('client_order_id', client_order_id),),
        ).fetchall()
        return [
            Fill(
                row[0],
                row[1],
                row[2],
                Decimal(row[3]),
                datetime.fromisoformat(row[4]),
                row[5],
            )
            for row in rows
        ]

    # Reconciliation differences.

    def open_difference(self, account: str, description: str, *, at: datetime) -> int:
        """Record a reconciliation difference and return its number."""
        row = (
            _text('account', account),
            _moment('at', at),
            _text('description', description),
        )
        with self._transaction():
            cursor = self._db.execute(
                'INSERT INTO difference (account, opened_at, description) VALUES (?, ?, ?)',
                row,
            )
        return _count('difference_id', cursor.lastrowid, minimum=1)

    def close_difference(
        self, difference_id: int, explanation: str, *, at: datetime
    ) -> None:
        """Close an open difference with the owner's explanation."""
        row = (_moment('at', at), _text('explanation', explanation), difference_id)
        with self._transaction():
            changed = self._db.execute(
                'UPDATE difference SET closed_at = ?, explanation = ? '
                'WHERE difference_id = ? AND closed_at IS NULL',
                row,
            ).rowcount
            if changed != 1:
                message = f'no open difference {difference_id}'
                raise LedgerError(message)

    def has_open_difference(self, account: str) -> bool:
        """Tell whether the account has a reconciliation difference still open."""
        (count,) = self._db.execute(
            'SELECT count(*) FROM difference WHERE account = ? AND closed_at IS NULL',
            (_text('account', account),),
        ).fetchone()
        return count > 0

    # Kill switch.

    def set_kill_switch(
        self, account: str, *, is_set: bool, reason: str, at: datetime
    ) -> None:
        """Set or clear the account's kill switch, with the reason."""
        row = (
            _text('account', account),
            _moment('at', at),
            _flag('is_set', is_set),
            _text('reason', reason),
        )
        with self._transaction():
            self._db.execute('INSERT INTO kill_switch_event VALUES (?, ?, ?, ?)', row)

    def kill_switch_is_set(self, account: str) -> bool:
        """Tell whether the account's kill switch is set; the latest record decides."""
        row = self._db.execute(
            'SELECT is_set FROM kill_switch_event WHERE account = ? '
            'ORDER BY rowid DESC LIMIT 1',
            (_text('account', account),),
        ).fetchone()
        return row is not None and bool(row[0])
