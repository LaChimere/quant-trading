"""The SQLite ledger of batches, orders, fills and account records (design 4.1, 4.4, 8.4, D13).

The ledger is the program's record. IB's is the record of truth, and
recovery brings the ledger in line with it. Every change here is one
transaction that checks the state model first, so a crash leaves either the
old rows or the new ones. Times are stored as UTC text, amounts as decimal text.
"""

import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Self
from zoneinfo import ZoneInfo
lazy from collections.abc import Generator, Sequence
lazy from pathlib import Path
lazy from typing import BinaryIO

from quant_trading.common.records import (
    Commission,
    DailyValue,
    Distribution,
    Fill,
    IbIds,
    OrderTerms,
    OrderType,
    Target,
    TimeInForce,
)
from quant_trading.ledger.income import refund_pair, tax_evidence
from quant_trading.orders.fills import merge_fills
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import (
    UNFINISHED_ORDER_STATES,
    BatchState,
    OrderState,
    Source,
    batch_can_close,
    check_batch_transition,
    check_order_transition,
)
from quant_trading.run.schedule import exchange_sessions

SCHEMA_VERSION = 6
_AUDIT_VERSION = 5
_VALIDATION_VERSION = 4
_DETAIL_VERSION = 3
BUSY_SECONDS = 5.0
"""How long a write waits for another connection before it fails."""
_MAX_INTEGER = 2**63 - 1
_MAX_AMOUNT = Decimal('1E+18')
_PERM_PREFIX = 'PERM-'


class AdjustmentSource(StrEnum):
    """Who an adjustment event comes from."""

    OWNER = 'owner'
    IB_RECORD = 'ib_record'


_LIMIT_TYPES = frozenset({OrderType.LIMIT, OrderType.LIMIT_ON_CLOSE})
_CLOSE_TYPES = frozenset({OrderType.MARKET_ON_CLOSE, OrderType.LIMIT_ON_CLOSE})


def _one_of(values: type[StrEnum]) -> str:
    """Return the SQL list of an enumeration's values."""
    return ', '.join(f"'{value}'" for value in values)


ORIGINAL_SCHEMA = f"""
CREATE TABLE batch (
    batch_id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ({_one_of(BatchState)})),
    manual INTEGER NOT NULL CHECK (manual IN (0, 1)),
    evaluation_day TEXT NOT NULL,
    fill_session TEXT NOT NULL,
    cutoff TEXT NOT NULL,
    capital TEXT NOT NULL,
    config_version INTEGER NOT NULL CHECK (config_version >= 1),
    config_hash TEXT NOT NULL,
    flex_compared_at TEXT
) STRICT;
CREATE TABLE batch_snapshot (
    batch_id TEXT NOT NULL REFERENCES batch,
    contract_id INTEGER NOT NULL,
    series TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (batch_id, contract_id, series)
) STRICT;
CREATE TABLE batch_event (
    batch_id TEXT NOT NULL REFERENCES batch,
    at TEXT NOT NULL,
    state TEXT NOT NULL,
    note TEXT NOT NULL
) STRICT;
CREATE TABLE target (
    batch_id TEXT NOT NULL REFERENCES batch,
    strategy_id TEXT NOT NULL,
    contract_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    price TEXT NOT NULL,
    PRIMARY KEY (batch_id, strategy_id, contract_id)
) STRICT;
CREATE TABLE "order" (
    client_order_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batch,
    contract_id INTEGER NOT NULL,
    side TEXT NOT NULL CHECK (side IN ({_one_of(Side)})),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    order_type TEXT NOT NULL CHECK (order_type IN ({_one_of(OrderType)})),
    time_in_force TEXT NOT NULL CHECK (time_in_force IN ({_one_of(TimeInForce)})),
    limit_price TEXT,
    state TEXT CHECK (state IN ({_one_of(OrderState)})),
    filled_quantity INTEGER NOT NULL CHECK (filled_quantity BETWEEN 0 AND quantity),
    client_id INTEGER,
    venue_order_id TEXT,
    cancel_requested_at TEXT
) STRICT;
CREATE UNIQUE INDEX order_batch_contract ON "order" (batch_id, contract_id);
CREATE TABLE order_event (
    client_order_id TEXT NOT NULL REFERENCES "order",
    at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ({_one_of(Source)})),
    state TEXT NOT NULL,
    filled_quantity INTEGER NOT NULL,
    note TEXT NOT NULL
) STRICT;
CREATE INDEX order_event_order ON order_event (client_order_id);
CREATE TABLE fill (
    execution_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL REFERENCES "order",
    contract_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    price TEXT NOT NULL,
    at TEXT NOT NULL,
    origin TEXT NOT NULL
) STRICT;
CREATE INDEX fill_order ON fill (client_order_id);
CREATE TABLE adjustment (
    adjustment_id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ({_one_of(AdjustmentSource)})),
    kind TEXT NOT NULL,
    contract_id INTEGER,
    quantity INTEGER,
    evidence TEXT NOT NULL,
    note TEXT NOT NULL
) STRICT;
CREATE TABLE difference (
    difference_id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    description TEXT NOT NULL,
    closed_at TEXT,
    adjustment_id INTEGER REFERENCES adjustment
) STRICT;
CREATE TABLE confirmation (
    account TEXT NOT NULL,
    at TEXT NOT NULL,
    rule TEXT NOT NULL,
    series TEXT,
    day TEXT,
    question TEXT NOT NULL,
    confirmed INTEGER NOT NULL CHECK (confirmed IN (0, 1))
) STRICT;
CREATE TABLE kill_switch_event (
    account TEXT NOT NULL,
    at TEXT NOT NULL,
    is_set INTEGER NOT NULL CHECK (is_set IN (0, 1)),
    reason TEXT NOT NULL
) STRICT;
"""


_PAPER_SCHEMA = """
CREATE TABLE paper_launch (
    account TEXT PRIMARY KEY,
    day TEXT NOT NULL
) STRICT;
CREATE TABLE paper_day (
    account TEXT NOT NULL REFERENCES paper_launch,
    day TEXT NOT NULL,
    opening TEXT NOT NULL,
    nav TEXT NOT NULL,
    cash TEXT NOT NULL,
    stock TEXT NOT NULL,
    commissions TEXT NOT NULL,
    dividends TEXT NOT NULL,
    withholding TEXT NOT NULL,
    flows TEXT NOT NULL,
    interest TEXT NOT NULL,
    dividend_change TEXT NOT NULL,
    interest_change TEXT NOT NULL,
    ex_contracts TEXT,
    PRIMARY KEY (account, day)
) STRICT;
CREATE TABLE paper_job (
    account TEXT NOT NULL,
    job TEXT NOT NULL CHECK (job IN ('run', 'settle')),
    day TEXT NOT NULL,
    started TEXT NOT NULL,
    finished TEXT NOT NULL,
    succeeded INTEGER NOT NULL CHECK (succeeded IN (0, 1)),
    delayed INTEGER NOT NULL CHECK (delayed IN (0, 1)),
    config_hash TEXT NOT NULL,
    PRIMARY KEY (account, job, day, started)
) STRICT;
"""
SUMMARY_SCHEMA = ORIGINAL_SCHEMA + _PAPER_SCHEMA
_DETAIL_SCHEMA = """
CREATE TABLE paper_cap (
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    capital TEXT NOT NULL,
    PRIMARY KEY (account, day),
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
CREATE TABLE paper_income (
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    contract_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('accrual', 'cash')),
    value_date TEXT NOT NULL,
    dividend TEXT NOT NULL,
    withholding TEXT NOT NULL,
    ex_date TEXT,
    pay_date TEXT,
    action_id TEXT NOT NULL,
    transaction_id TEXT NOT NULL,
    original_id TEXT NOT NULL,
    code TEXT NOT NULL,
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
CREATE TABLE paper_commission (
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    contract_id INTEGER NOT NULL,
    execution_id TEXT NOT NULL,
    order_ref TEXT NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (account, day, execution_id),
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
"""
DETAIL_SCHEMA = SUMMARY_SCHEMA + _DETAIL_SCHEMA
_VALIDATION_SCHEMA = """
CREATE TABLE paper_validation (
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    generated TEXT NOT NULL,
    interest_balance TEXT NOT NULL,
    dividend_balance TEXT NOT NULL,
    cash_section INTEGER NOT NULL CHECK (cash_section IN (0, 1)),
    trades_section INTEGER NOT NULL CHECK (trades_section IN (0, 1)),
    PRIMARY KEY (account, day),
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
"""
VALIDATED_SCHEMA = DETAIL_SCHEMA + _VALIDATION_SCHEMA
_AUDIT_SCHEMA = """
CREATE TABLE paper_limit (
    account TEXT NOT NULL REFERENCES paper_launch,
    effective TEXT NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (account, effective)
) STRICT;
CREATE TABLE paper_exception (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    adjustment_id INTEGER UNIQUE REFERENCES adjustment,
    cash TEXT,
    prior_statement TEXT,
    revised_statement TEXT,
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
"""
AUDITED_SCHEMA = VALIDATED_SCHEMA + _AUDIT_SCHEMA
_REVIEW_SCHEMA = """
CREATE TABLE paper_exception (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    adjustment_id INTEGER REFERENCES adjustment,
    cash TEXT,
    prior_statement TEXT,
    revised_statement TEXT,
    replaces INTEGER UNIQUE REFERENCES paper_exception,
    refund INTEGER,
    withholding TEXT,
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
CREATE TABLE paper_limit_change (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL REFERENCES paper_launch,
    previous TEXT NOT NULL,
    old_amount TEXT NOT NULL,
    effective TEXT NOT NULL,
    amount TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    reason TEXT NOT NULL
) STRICT;
CREATE TABLE paper_transfer (
    account TEXT NOT NULL,
    day TEXT NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (account, day),
    FOREIGN KEY (account, day) REFERENCES paper_day
) STRICT;
"""
SCHEMA = AUDITED_SCHEMA.partition('CREATE TABLE paper_exception')[0] + _REVIEW_SCHEMA
_REVIEW_MIGRATION = (
    'ALTER TABLE paper_exception RENAME TO prior_exception',
    *_REVIEW_SCHEMA.split(';'),
    (
        'INSERT INTO paper_exception (id, account, day, recorded_at, reason, adjustment_id, cash, prior_statement, revised_statement, replaces) '
        'SELECT *, CASE WHEN adjustment_id IS NULL THEN '
        'lag(id) OVER (PARTITION BY account, day, adjustment_id ORDER BY id) END FROM prior_exception'
    ),
    'DROP TABLE prior_exception',
)


@dataclass(frozen=True, slots=True)
class PaperException:
    """A single confirmed position event or replacement of one daily statement."""

    day: date
    reason: str
    at: datetime
    adjustment_id: int | None = None
    contract: int | None = None
    quantity: int = 0
    cash: Decimal = Decimal(0)
    number: int | None = None
    replaces: int | None = None
    superseded_by: int | None = None
    refund: int | None = None
    withholding: str | None = None
    tax_evidence: str | None = None


@dataclass(frozen=True, slots=True)
class PaperJob:
    """An observed scheduled attempt, independent of the retry counter."""

    job: str
    day: date
    started: datetime
    finished: datetime
    succeeded: bool
    delayed: bool
    config_hash: str


def _expected_schema(schema: str) -> frozenset[tuple[str, str, str]]:
    """Return the type, name and SQL of every object a ledger file holds."""
    scratch = sqlite3.connect(':memory:')
    try:
        for statement in schema.split(';'):
            if statement.strip():
                scratch.execute(statement)
        return _schema_of(scratch)
    finally:
        scratch.close()


def _schema_of(connection: sqlite3.Connection) -> frozenset[tuple[str, str, str]]:
    """Return the type, name and SQL of every object the file's author created.

    SQLite's own tables, such as the statistics `ANALYZE` writes, are left out.
    """
    rows = connection.execute(
        'SELECT type, name, sql FROM sqlite_schema '
        "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    ).fetchall()
    return frozenset((str(kind), str(name), str(sql)) for kind, name, sql in rows)


_LABEL = re.compile(r'[a-z0-9]{1,12}')
BATCH_PREFIX = 'qt'
"""Every batch id, and so every order reference the program sends, starts with this."""


def batch_id(label: str, evaluation_day: date, number: int) -> str:
    """Build a batch id from the account's label, the evaluation day and a number.

    The label comes from the configuration and is never the account id: the
    batch id travels in order references, file names and reports.
    """
    if type(label) is not str or not _LABEL.fullmatch(label):
        message = f'label must be 1 to 12 lowercase letters and digits, got {label!r}'
        raise ValueError(message)
    day = _day('evaluation_day', evaluation_day).replace('-', '')
    return f'{BATCH_PREFIX}-{label}-{day}-{_count("number", number, minimum=1)}'


def check_label(label: str, account: str) -> None:
    """Refuse a label that is the account id in another case, which its form alone allows."""
    if type(label) is not str or not _LABEL.fullmatch(label):
        message = f'label must be 1 to 12 lowercase letters and digits, got {label!r}'
        raise ValueError(message)
    if label == _text('account', account).lower():
        message = 'the label must not be the account id'
        raise ValueError(message)


class LedgerError(ValueError):
    """A change the ledger refuses, or a row or file it does not hold."""


class LedgerBusyError(LedgerError):
    """Another connection kept the file locked for longer than a reader waits."""


class BackfillError(LedgerError):
    """An import conflict that can be reported without exposing the account."""


def is_busy(error: sqlite3.Error) -> bool:
    """Tell whether SQLite gave up because another connection holds the file."""
    code = getattr(error, 'sqlite_errorcode', None)
    return isinstance(code, int) and code & 0xFF in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


@dataclass(frozen=True, slots=True)
class Blocks:
    """What the ledger holds for an account that keeps a run from a new batch."""

    unfinished_orders: int
    open_differences: int
    kill_switch: bool

    def __bool__(self) -> bool:
        """Tell whether anything blocks."""
        return bool(self.unfinished_orders or self.open_differences or self.kill_switch)


MARKET_ON_OPEN = OrderTerms(OrderType.MARKET, TimeInForce.OPENING_AUCTION)
"""The MVP's order (D14)."""


@dataclass(frozen=True, slots=True)
class SnapshotUse:
    """One price snapshot a batch was computed from."""

    contract_id: int
    series: str
    name: str
    """The snapshot file's name, which carries its download time and content hash."""


@dataclass(frozen=True, slots=True)
class Confirmation:
    """What was confirmed: a question of the data checks, or the formal settings."""

    account: str
    at: datetime
    rule: str
    series: str | None
    day: date | None
    question: str
    confirmed: bool


@dataclass(frozen=True, slots=True)
class NewOrder:
    """An order as the approval report shows it."""

    client_order_id: str
    order: Order
    terms: OrderTerms


@dataclass(frozen=True, slots=True)
class NewBatch:
    """What a batch holds when it is prepared: the facts fixed at approval."""

    batch_id: str
    """The program's batch id; each order's IB `orderRef` carries it."""
    account: str
    manual: bool
    """The owner replaced the rule's target (O7)."""
    evaluation_day: date
    fill_session: date
    cutoff: datetime
    capital: Decimal
    config_version: int
    config_hash: str
    """The configuration the batch was computed under."""
    snapshots: tuple[SnapshotUse, ...]
    """The price snapshots the batch was computed from, one per instrument and series."""
    targets: tuple[Target, ...]
    orders: tuple[NewOrder, ...]
    note: str = ''
    """Goes into the batch's first event."""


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
    capital: Decimal
    config_version: int
    config_hash: str
    flex_compared_at: datetime | None
    """When the batch's fills were compared with the Flex query; None while that is owed."""


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """One order as the ledger holds it."""

    client_order_id: str
    batch_id: str
    order: Order
    terms: OrderTerms
    state: OrderState | None
    """None until the batch is sent: the order is approved or awaits approval."""
    filled_quantity: int
    client_id: int | None
    venue_order_id: str | None
    cancel_requested_at: datetime | None


@dataclass(frozen=True, slots=True)
class OrderUpdate:
    """An order's state and filled quantity, and who reports them."""

    state: OrderState
    filled_quantity: int
    source: Source
    note: str = ''
    """An owner resolution carries its evidence here."""
    ids: IbIds | None = None
    """Stored in the same transaction, as on an acknowledgment."""


@dataclass(frozen=True, slots=True)
class BatchEvent:
    """One recorded state of a batch, such as its approval."""

    at: datetime
    state: BatchState
    note: str


@dataclass(frozen=True, slots=True)
class OrderEvent:
    """One recorded change of an order."""

    at: datetime
    source: Source
    state: OrderState
    filled_quantity: int
    note: str


@dataclass(frozen=True, slots=True)
class Adjustment:
    """An event outside the program's orders that explains a position or cash change."""

    account: str
    at: datetime
    source: AdjustmentSource
    kind: str
    """Such as an opening position, a manual trade, a split or a deposit."""
    contract_id: int | None
    quantity: int | None
    """The signed change in shares; None when no position changes."""
    evidence: str
    note: str = ''


@dataclass(frozen=True, slots=True)
class Difference:
    """An open reconciliation difference."""

    difference_id: int
    account: str
    opened_at: datetime
    description: str


def _text(name: str, value: object) -> str:
    """Refuse anything that is not a non-empty string."""
    if type(value) is not str or not value.strip():
        message = f'{name} must be a non-empty string, got {value!r}'
        raise TypeError(message)
    return value


def _name(name: str, value: object) -> str:
    """Return a name as plain text; an enumeration member of text kind counts as its value."""
    if not isinstance(value, str) or not value.strip():
        message = f'{name} must be a non-empty string, got {value!r}'
        raise TypeError(message)
    return str(value)


def _note(value: object) -> str:
    """Refuse a note that is not a string; it may be empty."""
    if type(value) is not str:
        message = f'note must be a string, got {value!r}'
        raise TypeError(message)
    return value


def _count(name: str, value: object, *, minimum: int) -> int:
    """Refuse anything that is not a whole number from `minimum` to SQLite's largest."""
    if type(value) is not int:
        message = f'{name} must be a whole number, got {value!r}'
        raise TypeError(message)
    if not minimum <= value <= _MAX_INTEGER:
        message = f'{name} must be from {minimum} to {_MAX_INTEGER}, got {value}'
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


def _amount(name: str, value: object) -> str:
    """Return a positive amount below 1E+18 as text."""
    if type(value) is not Decimal or not value.is_finite():
        message = f'{name} must be a finite Decimal, got {value!r}'
        raise TypeError(message)
    if not 0 < value < _MAX_AMOUNT:
        message = f'{name} must be above zero and below {_MAX_AMOUNT}, got {value}'
        raise ValueError(message)
    return str(value)


def _terms(terms: object) -> tuple[str, str, str | None]:
    """Return an order's terms as stored; a limit price goes with a limit type only."""
    if type(terms) is not OrderTerms:
        message = f'terms must be OrderTerms, got {terms!r}'
        raise TypeError(message)
    order_type, time_in_force = (
        OrderType(terms.order_type),
        TimeInForce(terms.time_in_force),
    )
    if order_type in _CLOSE_TYPES and time_in_force is not TimeInForce.DAY:
        message = f'a {order_type} order is a day order, not {time_in_force}'
        raise LedgerError(message)
    if (order_type in _LIMIT_TYPES) != (terms.limit_price is not None):
        wants = 'needs a' if order_type in _LIMIT_TYPES else 'takes no'
        message = f'a {order_type} order {wants} limit price'
        raise LedgerError(message)
    limit = (
        None if terms.limit_price is None else _amount('limit_price', terms.limit_price)
    )
    return order_type, time_in_force, limit


def _ids_note(ids: IbIds) -> str:
    """Describe IB ids for an order event."""
    return f'ids: client {ids.client_id}, venue {ids.venue_order_id}'


def _filled_fits(state: OrderState, filled: int, quantity: int) -> bool:
    """Tell whether a filled quantity is possible in a state."""
    match state:
        case OrderState.PLANNED | OrderState.DENIED | OrderState.SUBMITTED:
            return filled == 0
        case OrderState.PARTIALLY_FILLED:
            return filled > 0
        case OrderState.FILLED:
            return filled == quantity
        case OrderState.CANCELLED | OrderState.EXPIRED:
            return filled < quantity
        case OrderState.SUBMIT_UNKNOWN:
            return True


def _order_record(row: tuple[Any, ...]) -> OrderRecord:
    """Build an order record from a whole row of the order table, in column order."""
    return OrderRecord(
        client_order_id=row[0],
        batch_id=row[1],
        order=Order(row[2], Side(row[3]), row[4]),
        terms=OrderTerms(
            OrderType(row[5]),
            TimeInForce(row[6]),
            None if row[7] is None else Decimal(row[7]),
        ),
        state=None if row[8] is None else OrderState(row[8]),
        filled_quantity=row[9],
        client_id=row[10],
        venue_order_id=row[11],
        cancel_requested_at=None
        if row[12] is None
        else datetime.fromisoformat(row[12]),
    )


def _batch_record(row: tuple[Any, ...]) -> BatchRecord:
    """Build a batch record from a whole row of the batch table, in column order."""
    return BatchRecord(
        batch_id=row[0],
        account=row[1],
        state=BatchState(row[2]),
        manual=bool(row[3]),
        evaluation_day=date.fromisoformat(row[4]),
        fill_session=date.fromisoformat(row[5]),
        cutoff=datetime.fromisoformat(row[6]),
        capital=Decimal(row[7]),
        config_version=row[8],
        config_hash=row[9],
        flex_compared_at=None if row[10] is None else datetime.fromisoformat(row[10]),
    )


def _effective(limits: list[tuple[date, Decimal]], day: date) -> tuple[date, Decimal]:
    for effective, amount in reversed(limits):
        if effective <= day:
            return effective, amount
    message = f'no recorded capital limit for {day}'
    raise BackfillError(message)


class Ledger:
    """One SQLite ledger file. `create` it once, `open` it afterwards, and close it."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Wrap a connection that `create` or `open` has prepared."""
        self._db = connection

    @staticmethod
    def _connect(path: Path, mode: str) -> sqlite3.Connection:
        """Connect in read-write (`rw`) or create (`rwc`) mode."""
        connection = sqlite3.connect(
            f'{path.resolve().as_uri()}?mode={mode}',
            uri=True,
            isolation_level=None,
            timeout=BUSY_SECONDS,
        )
        try:
            connection.execute('PRAGMA foreign_keys = ON')
            connection.execute('PRAGMA synchronous = FULL')
        except BaseException:
            connection.close()
            raise
        return connection

    @classmethod
    def create(cls, path: Path) -> Self:
        """Create a new ledger file at `path`; refuse a path that already exists.

        The file is claimed first, so of several processes one creates it. If
        writing the tables fails, the file is removed again.
        """
        try:
            path.open('x').close()
        except OSError as error:
            message = f'cannot create a ledger at {path}: {error}'
            raise LedgerError(message) from error
        try:
            ledger = cls(cls._connect(path, 'rw'))
            try:
                with ledger._transaction():
                    for statement in SCHEMA.split(';'):
                        if statement.strip():
                            ledger._db.execute(statement)
                    ledger._db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            except BaseException:
                ledger.close()
                raise
        except BaseException:
            path.unlink()
            raise
        return ledger

    @classmethod
    def open(cls, path: Path) -> Self:
        """Open an existing ledger file.

        A missing file is an error, so a mistyped path never gives an empty
        ledger. A file that is not exactly a ledger of this schema version,
        that cannot be written, or that another program has switched to
        another journal mode is refused and never changed.
        """
        if path.is_file() and not (
            os.access(path, os.W_OK) and os.access(path.parent, os.W_OK)
        ):
            message = (
                f'cannot open a ledger at {path}: the file or its folder is read-only'
            )
            raise LedgerError(message)
        try:
            connection = cls._connect(path, 'rw')
        except sqlite3.DatabaseError as error:
            message = f'cannot open a ledger at {path}: {error}'
            raise LedgerError(message) from error
        try:
            problem = cls._problem(connection)
        except sqlite3.DatabaseError as error:
            problem = str(error)
        if problem:
            connection.close()
            message = f'{path} is not a usable ledger: {problem}'
            raise LedgerError(message)
        return cls(connection)

    @classmethod
    def open_read_only(cls, path: Path) -> Self:
        """Open an existing ledger file for reading; nothing in it can be changed.

        The file and its folder need not be writable. A file another
        connection keeps locked raises `LedgerBusyError`. A file a run left
        half-written cannot be read this way, because reading it would first
        have to undo the unfinished change; `open` does that.
        """
        try:
            connection = cls._connect(path, 'ro')
        except sqlite3.DatabaseError as error:
            if is_busy(error):
                message = f'the ledger at {path} is busy'
                raise LedgerBusyError(message) from error
            message = f'cannot open a ledger at {path}: {error}'
            raise LedgerError(message) from error
        try:
            problem = cls._problem(connection)
        except sqlite3.DatabaseError as error:
            connection.close()
            if is_busy(error):
                message = f'the ledger at {path} is busy'
                raise LedgerBusyError(message) from error
            message = f'{path} is not a usable ledger: {error}'
            raise LedgerError(message) from error
        if problem:
            connection.close()
            message = f'{path} is not a usable ledger: {problem}'
            raise LedgerError(message)
        return cls(connection)

    @contextmanager
    def snapshot(self) -> Generator[None]:
        """Run the block's reads as one read transaction, so they see one state."""
        self._db.execute('BEGIN')
        try:
            yield
        finally:
            if self._db.in_transaction:
                self._db.execute('ROLLBACK')

    @staticmethod
    def _problem(connection: sqlite3.Connection) -> str:
        """Say what is wrong with an opened file, or return an empty string."""
        (version,) = connection.execute('PRAGMA user_version').fetchone()
        if version not in (1, 2, 3, 4, 5, SCHEMA_VERSION):
            return f'schema version {version}, not {SCHEMA_VERSION}'
        if _schema_of(connection) != _expected_schema(
            {
                1: ORIGINAL_SCHEMA,
                2: SUMMARY_SCHEMA,
                3: DETAIL_SCHEMA,
                4: VALIDATED_SCHEMA,
                5: AUDITED_SCHEMA,
                SCHEMA_VERSION: SCHEMA,
            }[version]
        ):
            return "its tables are not the ledger's"
        (journal,) = connection.execute('PRAGMA journal_mode').fetchone()
        if journal != 'delete':
            return f'journal mode {journal}, not delete'
        return ''

    def close(self) -> None:
        """Close the file."""
        self._db.close()

    @contextmanager
    def _transaction(self) -> Generator[None]:
        """Run the block as one write transaction, undone if it or its commit fails."""
        try:
            self._db.execute('BEGIN IMMEDIATE')
            yield
            self._db.execute('COMMIT')
        except BaseException:
            if self._db.in_transaction:
                self._db.execute('ROLLBACK')
            raise

    def version(self) -> int:
        """Return the validated schema version in this transaction."""
        return int(self._db.execute('PRAGMA user_version').fetchone()[0])

    def paper_launch(self, account: str) -> date | None:
        """Return the first expected session even if its report is missing."""
        if self.version() == 1:
            return None
        row = self._db.execute(
            'SELECT day FROM paper_launch WHERE account = ?', (account,)
        ).fetchone()
        return date.fromisoformat(row[0]) if row else None

    def daily_values(self, account: str) -> dict[date, DailyValue]:
        """Read the account's imported sessions in date order."""
        if self.version() == 1:
            return {}
        values: dict[date, DailyValue] = {}
        for _, day, *amounts, contracts in self._db.execute(
            'SELECT * FROM paper_day WHERE account = ? ORDER BY day', (account,)
        ):
            session = date.fromisoformat(day)
            ex = None if contracts is None else frozenset(map(int, contracts.split()))
            values[session] = DailyValue(
                session, *map(Decimal, amounts), ex_contracts=ex
            )
        if self.version() >= _DETAIL_VERSION:
            self._read_details(account, values)
        if self.version() >= _VALIDATION_VERSION:
            for (
                _,
                day,
                generated,
                interest,
                dividends,
                cash,
                trades,
            ) in self._db.execute(
                'SELECT * FROM paper_validation WHERE account = ?', (account,)
            ):
                session = date.fromisoformat(day)
                values[session] = replace(
                    values[session],
                    generated=datetime.fromisoformat(generated),
                    interest_balance=Decimal(interest),
                    dividend_balance=Decimal(dividends),
                    cash_section=bool(cash),
                    trades_section=bool(trades),
                )
        if self.version() == SCHEMA_VERSION:
            for day, amount in self._db.execute(
                'SELECT day, amount FROM paper_transfer WHERE account=?', (account,)
            ):
                session = date.fromisoformat(day)
                values[session] = replace(
                    values[session], asset_transfer=Decimal(amount)
                )
        if self.version() >= _AUDIT_VERSION:
            self._apply_limits(account, values)
        return values

    def _apply_limits(self, account: str, values: dict[date, DailyValue]) -> None:
        limits = self._limits(account)
        for day, value in values.items():
            if value.capital is not None and limits:
                _, limit = _effective(limits, day)
                values[day] = replace(
                    value, limit=limit, capital=min(limit, value.opening)
                )

    def _read_details(self, account: str, values: dict[date, DailyValue]) -> None:
        for day, amount in self._db.execute(
            'SELECT day, capital FROM paper_cap WHERE account = ?', (account,)
        ):
            session = date.fromisoformat(day)
            values[session] = replace(values[session], capital=Decimal(amount))
        income: dict[date, list[Distribution]] = defaultdict(list)
        charges: dict[date, list[Commission]] = defaultdict(list)
        for row in self._db.execute(
            'SELECT * FROM paper_income WHERE account = ? ORDER BY rowid', (account,)
        ):
            session = date.fromisoformat(row[1])
            item = Distribution(
                row[2],
                row[3],
                date.fromisoformat(row[4]),
                Decimal(row[5]),
                Decimal(row[6]),
                date.fromisoformat(row[7]) if row[7] else None,
                date.fromisoformat(row[8]) if row[8] else None,
                row[9],
                row[10],
                row[11],
                row[12],
            )
            income[session].append(item)
        for _, day, contract, execution, order, amount in self._db.execute(
            'SELECT * FROM paper_commission WHERE account = ? ORDER BY rowid',
            (account,),
        ):
            session = date.fromisoformat(day)
            charges[session].append(
                Commission(contract, execution, order, Decimal(amount))
            )
        for session in income.keys() | charges.keys():
            values[session] = replace(
                values[session],
                distributions=tuple(income[session]),
                fees=tuple(charges[session]),
            )

    def _write_details(self, account: str, value: DailyValue, capital: Decimal) -> None:
        day = value.day.isoformat()
        self._db.execute(
            'INSERT INTO paper_cap VALUES (?, ?, ?) ON CONFLICT (account, day) DO NOTHING',
            (account, day, _amount('capital', capital)),
        )
        if (
            value.generated is None
            or value.interest_balance is None
            or value.dividend_balance is None
        ):
            message = 'a final Activity report with both accrual balances is required'
            raise BackfillError(message)
        self._db.execute(
            'INSERT INTO paper_validation VALUES (?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT (account, day) DO UPDATE SET cash_section=excluded.cash_section, '
            'trades_section=excluded.trades_section, generated=excluded.generated',
            (
                account,
                day,
                _moment('generated', value.generated),
                str(value.interest_balance),
                str(value.dividend_balance),
                value.cash_section,
                value.trades_section,
            ),
        )
        if value.asset_transfer is not None:
            self._db.execute(
                'INSERT OR REPLACE INTO paper_transfer VALUES (?,?,?)',
                (account, day, str(value.asset_transfer)),
            )
        self._db.executemany(
            'INSERT INTO paper_income VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            [
                (
                    account,
                    day,
                    item.contract,
                    item.kind,
                    item.value_date.isoformat(),
                    str(item.dividend),
                    str(item.withholding),
                    item.ex_date.isoformat() if item.ex_date else None,
                    item.pay_date.isoformat() if item.pay_date else None,
                    item.action,
                    item.transaction,
                    item.original,
                    item.code,
                )
                for item in value.distributions
            ],
        )
        self._db.executemany(
            'INSERT INTO paper_commission VALUES (?, ?, ?, ?, ?, ?)',
            [
                (account, day, fee.contract, fee.execution, fee.order, str(fee.amount))
                for fee in value.fees
            ],
        )

    def first_evaluation(self, account: str) -> date | None:
        """Return the earliest batch date available as launch evidence."""
        first = self._db.execute(
            'SELECT min(evaluation_day) FROM batch WHERE account = ?', (account,)
        ).fetchone()[0]
        return date.fromisoformat(first) if first else None

    @contextmanager
    def _paper_write(self, backup: Path | None) -> Generator[None]:
        """Remove our exclusive backup only after a known rollback to the old schema."""
        created = None
        version = self.version()
        if version < SCHEMA_VERSION and backup is None:
            message = 'a backup is required before the paper upgrade'
            raise BackfillError(message)
        try:
            with self._transaction():
                version = self.version()
                if version < SCHEMA_VERSION and backup is not None:
                    fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, 'wb') as output:
                        created = os.fstat(fd)
                        self._backup_legacy(backup, output)
                    additions = (
                        _PAPER_SCHEMA,
                        _DETAIL_SCHEMA,
                        _VALIDATION_SCHEMA,
                        _AUDIT_SCHEMA,
                        ';'.join(_REVIEW_MIGRATION),
                    )
                    for schema in additions[version - 1 :]:
                        for statement in schema.split(';'):
                            if statement.strip():
                                self._db.execute(statement)
                    if _DETAIL_VERSION <= version < _AUDIT_VERSION:
                        self._db.execute(
                            'INSERT INTO paper_limit '
                            'SELECT account, day, capital FROM (SELECT account, day, capital, '
                            'lag(capital) OVER (PARTITION BY account ORDER BY day) AS previous FROM paper_cap) '
                            'WHERE previous IS NULL OR previous != capital'
                        )
                    self._db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
                yield
        except BaseException:
            if (
                created
                and backup
                and not self._db.in_transaction
                and self.version() == version
                and backup.exists()
                and os.path.samestat(created, backup.lstat())
            ):
                backup.unlink()
            raise

    def _backup_legacy(self, path: Path, output: BinaryIO) -> None:
        """Verify a durable copy before modifying the schema."""
        data = self._db.serialize()
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
        if path.read_bytes() != data:
            message = 'could not verify the ledger backup'
            raise BackfillError(message)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def backfill(
        self,
        account: str,
        launch: date,
        days: Sequence[DailyValue],
        *,
        capital: Decimal,
        backup: Path | None = None,
    ) -> int:
        """Upgrade and insert together. Exact repeats are inert, conflicts roll back."""
        inserted = 0
        with self._paper_write(backup):
            first = self.first_evaluation(account)
            if not days or (first and launch > first):
                message = 'supply statements and a launch no later than the first batch'
                raise BackfillError(message)
            if self.paper_launch(account) not in (None, launch):
                message = 'the launch session differs from the first import'
                raise BackfillError(message)
            self._db.execute(
                'INSERT OR IGNORE INTO paper_launch VALUES (?, ?)',
                (account, launch.isoformat()),
            )
            self._db.execute(
                'INSERT OR IGNORE INTO paper_limit VALUES (?,?,?)',
                (account, launch.isoformat(), _amount('capital', capital)),
            )
            limits = self._limits(account)
            known = self.daily_values(account)
            if capital != limits[-1][1] and any(row.day not in known for row in days):
                message = 'capital cap conflicts with the recorded schedule, set paper-cap --effective before importing'
                raise BackfillError(message)
            self._check_caps(account, known, days, limits)
            for value in days:
                previous = known.get(value.day)
                _, limit = _effective(limits, value.day)
                available = min(limit, value.opening)
                if self._add_day(account, launch, value, previous, available):
                    known[value.day] = replace(value, capital=available, limit=limit)
                    inserted += 1
        return inserted

    def _limits(self, account: str) -> list[tuple[date, Decimal]]:
        return [
            (date.fromisoformat(day), Decimal(amount))
            for day, amount in self._db.execute(
                'SELECT effective, amount FROM paper_limit WHERE account=? ORDER BY effective',
                (account,),
            )
        ]

    def limit_history(self, account: str) -> list[str]:
        """Return active effective dates and every correction in the order recorded."""
        if self.version() < _AUDIT_VERSION:
            return []
        lines = [
            f'capital limit {day} ET: {amount} (active)'
            for day, amount in self._limits(account)
        ]
        if self.version() == SCHEMA_VERSION:
            lines.extend(
                f'capital limit {prior} ET: {old} (superseded by {effective} ET: {amount}), {reason}'
                for prior, old, effective, amount, reason in self._db.execute(
                    'SELECT previous,old_amount,effective,amount,reason FROM paper_limit_change WHERE account=? ORDER BY id',
                    (account,),
                )
            )
        return lines

    def _replace_limit(
        self,
        account: str,
        effective: date,
        amount: Decimal,
        previous: date,
        reason: str,
        at: datetime,
    ) -> None:
        limits = dict(self._limits(account))
        if (
            previous not in limits
            or previous == self.paper_launch(account)
            or effective <= min(limits)
            or (effective in limits and effective != previous)
        ):
            message = 'select one existing non-launch limit and a distinct effective date after launch'
            raise BackfillError(message)
        if not reason.strip() or not reason.isprintable():
            message = 'a limit correction requires a single-line reason'
            raise BackfillError(message)
        self._db.execute(
            'INSERT INTO paper_limit_change (account,previous,old_amount,effective,amount,recorded_at,reason) VALUES(?,?,?,?,?,?,?)',
            (
                account,
                previous.isoformat(),
                str(limits[previous]),
                effective.isoformat(),
                _amount('capital', amount),
                _moment('at', at),
                reason,
            ),
        )
        self._db.execute(
            'UPDATE paper_limit SET effective=?,amount=? WHERE account=? AND effective=?',
            (effective.isoformat(), str(amount), account, previous.isoformat()),
        )
        known = self.daily_values(account)
        self._check_caps(account, known, list(known.values()), self._limits(account))
        self._db.executemany(
            'UPDATE paper_cap SET capital=? WHERE account=? AND day=?',
            [
                (str(row.capital), account, row.day.isoformat())
                for row in known.values()
                if row.capital is not None
            ],
        )

    def set_paper_limit(
        self,
        account: str,
        effective: date,
        amount: Decimal,
        *,
        backup: Path | None = None,
        previous: date | None = None,
        reason: str = '',
        at: datetime | None = None,
    ) -> None:
        """Append a dated limit or correct a specific effective date with history."""
        with self._paper_write(backup):
            if previous is not None:
                self._replace_limit(
                    account,
                    effective,
                    amount,
                    previous,
                    reason,
                    at or datetime.now(UTC),
                )
                return
            limits = self._limits(account)
            if (effective, amount) in limits:
                return
            if not limits or effective <= limits[-1][0]:
                message = 'backfill the launch first and append limit dates in increasing order'
                raise BackfillError(message)
            affected = self._db.execute(
                'SELECT 1 FROM paper_day WHERE account=? AND day>=? LIMIT 1',
                (account, effective.isoformat()),
            ).fetchone()
            if affected:
                message = 'effective date overlaps imported sessions'
                raise BackfillError(message)
            self._db.execute(
                'INSERT INTO paper_limit VALUES (?,?,?)',
                (account, effective.isoformat(), _amount('capital', amount)),
            )

    def _check_caps(
        self,
        account: str,
        known: dict[date, DailyValue],
        days: Sequence[DailyValue],
        limits: list[tuple[date, Decimal]],
    ) -> None:
        """Only compare a day's cap to decisions in the same effective period."""
        reported = {row.day: row for row in days} | known
        anchors = self._db.execute(
            'SELECT evaluation_day,capital FROM batch WHERE account=? ORDER BY evaluation_day,rowid',
            (account,),
        ).fetchall()
        for value in days:
            effective, limit = _effective(limits, value.day)
            applicable = [
                (day, amount)
                for day, amount in anchors
                if effective.isoformat() <= day <= value.day.isoformat()
            ]
            if not applicable:
                continue
            day, amount = applicable[-1]
            reference = reported.get(date.fromisoformat(day))
            allowed = {limit}
            if reference:
                allowed = {
                    min(limit, reference.nav),
                    min(limit, reference.cash + reference.stock),
                }
            if Decimal(amount) not in allowed:
                message = f'capital cap conflicts with batch sizing on {day}, verify the effective date before importing {value.day}'
                raise BackfillError(message)

    def _supplement(
        self, account: str, old: DailyValue, new: DailyValue
    ) -> DailyValue | None:
        """Accept only additive detail, preserving prior amounts and duplicate counts."""
        comparable = replace(
            new,
            capital=old.capital,
            limit=old.limit,
            asset_transfer=old.asset_transfer,
            generated=old.generated,
            distributions=old.distributions,
            fees=old.fees,
            cash_section=old.cash_section,
            trades_section=old.trades_section,
            ex_contracts=old.ex_contracts,
            interest_balance=old.interest_balance,
            dividend_balance=old.dividend_balance,
        )
        if (
            old != comparable
            or old.asset_transfer not in (None, new.asset_transfer)
            or old.interest_balance not in (None, new.interest_balance)
            or old.dividend_balance not in (None, new.dividend_balance)
            or not (old.ex_contracts or frozenset()).issubset(
                new.ex_contracts or frozenset()
            )
            or not Counter(old.distributions) <= Counter(new.distributions)
            or not Counter(old.fees) <= Counter(new.fees)
        ):
            message = f'conflicting Activity statement on {new.day}'
            raise BackfillError(message)
        income = tuple(
            (Counter(new.distributions) - Counter(old.distributions)).elements()
        )
        fees = tuple((Counter(new.fees) - Counter(old.fees)).elements())
        sections = (
            old.cash_section or new.cash_section,
            old.trades_section or new.trades_section,
        )
        if new.ex_contracts is not None and new.ex_contracts != old.ex_contracts:
            self._db.execute(
                'UPDATE paper_day SET ex_contracts = ? WHERE account = ? AND day = ?',
                (
                    ' '.join(map(str, sorted(new.ex_contracts))),
                    account,
                    new.day.isoformat(),
                ),
            )
        elif (
            old.generated
            and old.asset_transfer == new.asset_transfer
            and not income
            and not fees
            and sections == (old.cash_section, old.trades_section)
        ):
            return None
        return replace(
            new,
            distributions=income,
            fees=fees,
            cash_section=sections[0],
            trades_section=sections[1],
        )

    def _add_day(
        self,
        account: str,
        launch: date,
        value: DailyValue,
        previous: DailyValue | None,
        capital: Decimal,
    ) -> bool:
        """Fill absent sections without replacing earlier details, totals or caps."""
        if value.day < launch:
            message = f'pre-launch Activity statement on {value.day}'
            raise BackfillError(message)
        if previous:
            supplement = self._supplement(account, previous, value)
            if supplement is None:
                return False
            value = supplement
        if not previous:
            contracts = value.ex_contracts
            self._db.execute(
                'INSERT INTO paper_day VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    account,
                    value.day.isoformat(),
                    str(value.opening),
                    str(value.nav),
                    str(value.cash),
                    str(value.stock),
                    str(value.commissions),
                    str(value.dividends),
                    str(value.withholding),
                    str(value.flows),
                    str(value.interest),
                    str(value.dividend_change),
                    str(value.interest_change),
                    None
                    if contracts is None
                    else ' '.join(map(str, sorted(contracts))),
                ),
            )
        self._write_details(account, value, capital)
        return True

    def position_changes(self, account: str) -> dict[int, tuple[date, int, int]]:
        """Use explicit event dates and fall back to the recorded Eastern date."""
        result: dict[int, tuple[date, int, int]] = {}
        for key, at, contract, shares, note in self._db.execute(
            'SELECT adjustment_id, at, contract_id, quantity,note FROM adjustment '
            'WHERE account=? AND quantity IS NOT NULL AND quantity != 0',
            (account,),
        ):
            day = (
                datetime.fromisoformat(at)
                .astimezone(ZoneInfo('America/New_York'))
                .date()
            )
            if re.fullmatch(r'event day [0-9]{4}-[0-9]{2}-[0-9]{2}', note):
                day = date.fromisoformat(note.removeprefix('event day '))
            result[key] = (day, contract, shares)
        return result

    def paper_exceptions(self, account: str) -> list[PaperException]:
        """Return active and superseded decisions with their audit numbers."""
        version = self.version()
        if version < _AUDIT_VERSION:
            return []
        if version == SCHEMA_VERSION:
            rows = self._db.execute(
                'SELECT e.day,e.reason,e.recorded_at,e.adjustment_id,e.cash,a.contract_id,a.quantity,e.id,'
                'e.replaces,e.refund,e.withholding,e.revised_statement,n.id '
                'FROM paper_exception e LEFT JOIN adjustment a ON a.adjustment_id=e.adjustment_id AND a.account=e.account '
                'LEFT JOIN paper_exception n ON n.replaces=e.id AND n.account=e.account '
                'WHERE e.account=? ORDER BY e.id',
                (account,),
            )
        else:
            rows = self._db.execute(
                'SELECT e.day,e.reason,e.recorded_at,e.adjustment_id,e.cash,a.contract_id,a.quantity,e.id,'
                'NULL,NULL,NULL,NULL,NULL FROM paper_exception e LEFT JOIN adjustment a '
                'ON a.adjustment_id=e.adjustment_id AND a.account=e.account WHERE e.account=? ORDER BY e.id',
                (account,),
            )
        return [
            PaperException(
                date.fromisoformat(day),
                reason,
                datetime.fromisoformat(at),
                key,
                contract,
                quantity or 0,
                Decimal(cash or '0'),
                number,
                prior,
                next_id,
                refund,
                withholding,
                proof if refund else None,
            )
            for day, reason, at, key, cash, contract, quantity, number, prior, refund, withholding, proof, next_id in rows
        ]

    def adjustment_cash(
        self, account: str, day: date, values: dict[date, DailyValue]
    ) -> Decimal:
        """Infer net external adjustment cash from the statement and corrected executions."""
        value = values[day]
        if day == self.paper_launch(account):
            if value.interest_balance is None or value.dividend_balance is None:
                message = 'opening cash requires both accrual balances'
                raise BackfillError(message)
            previous = (
                value.opening
                - value.interest_balance
                + value.interest_change
                - value.dividend_balance
                + value.dividend_change
            )
        else:
            prior_day = exchange_sessions(
                day - timedelta(days=14), day - timedelta(days=1)
            )[-1].day
            if prior_day not in values or values[prior_day].nav != value.opening:
                message = (
                    'backfill the preceding statement before confirming adjustment cash'
                )
                raise BackfillError(message)
            previous = values[prior_day].cash
        proceeds = Decimal(0)
        for record in self.account_orders(account):
            if record.state is None or self.batch(record.batch_id).fill_session != day:
                continue
            fills = merge_fills(self.fills(record.client_order_id))
            if (
                record.state in UNFINISHED_ORDER_STATES
                or sum(f.quantity for f in fills) != record.filled_quantity
            ):
                message = (
                    f'settle the orders on {day} before confirming adjustment cash'
                )
                raise BackfillError(message)
            sign = 1 if record.order.side is Side.SELL else -1
            proceeds += sum(sign * f.quantity * f.price for f in fills)
        return (
            value.cash
            - previous
            - proceeds
            - value.commissions
            - value.dividends
            - value.withholding
            - value.interest
            - value.flows
        )

    def adjustment_issue(
        self,
        account: str,
        through: date,
        values: dict[date, DailyValue],
        items: tuple[PaperException, ...],
    ) -> str:
        """Recheck imported corrections and legacy confirmations against current evidence."""
        active = [
            item for item in items if item.adjustment_id and not item.superseded_by
        ]
        ids = {item.adjustment_id for item in active}
        for key, (day, _, _) in self.position_changes(account).items():
            if day <= through and key not in ids:
                return f'position adjustment {key} on {day} requires paper-confirm'
        dates = {item.day for item in active if item.day <= through}
        for value in values.values():
            if value.asset_transfer and value.day <= through and value.day not in dates:
                return f'assetTransfers on {value.day} needs a confirmed position adjustment'
        for day in dates:
            if day not in values:
                return f'missing statement for position adjustment on {day}'
            try:
                expected = self.adjustment_cash(account, day, values)
            except BackfillError as error:
                return str(error)
            if sum(item.cash for item in active if item.day == day) != expected:
                return f'confirmed cash on {day} differs from statement, expected {expected:f} USD'
        return ''

    def _check_exception(
        self,
        account: str,
        item: PaperException,
        values: dict[date, DailyValue],
        active: list[PaperException],
    ) -> None:
        key = item.adjustment_id
        event = self._db.execute(
            'SELECT at FROM adjustment WHERE account=? AND adjustment_id=? '
            'AND quantity IS NOT NULL AND quantity!=0',
            (account, key),
        ).fetchone()
        if (
            not event
            or item.day
            > datetime.fromisoformat(event[0])
            .astimezone(ZoneInfo('America/New_York'))
            .date()
        ):
            message = 'select a position adjustment of this account and a session no later than its recorded event'
            raise BackfillError(message)
        expected = self.adjustment_cash(account, item.day, values)
        expected -= sum(
            old.cash
            for old in active
            if old.adjustment_id and old.day == item.day and old.number != item.replaces
        )
        if item.cash != expected:
            message = f'adjustment cash differs from the statement on {item.day}, expected {expected:f} USD'
            raise BackfillError(message)

    def _revision(
        self, account: str, old: DailyValue, statement: DailyValue
    ) -> tuple[str, str] | None:
        if (
            old.capital is None
            or old.generated is None
            or statement.day != old.day
            or statement.generated is None
            or statement.generated < old.generated
        ):
            message = 'provide a revised statement for this day, at least as recent as the stored report'
            raise BackfillError(message)
        revised = replace(statement, capital=old.capital, limit=old.limit)
        if replace(revised, generated=old.generated) == old:
            return None
        self._revise_statement(account, revised, old.capital)
        return json.dumps(asdict(old), default=str, sort_keys=True), json.dumps(
            asdict(revised), default=str, sort_keys=True
        )

    def _review_item(
        self,
        account: str,
        item: PaperException,
        statement: DailyValue | None,
        values: dict[date, DailyValue],
        active: list[PaperException],
    ) -> tuple[str | None, str | None] | None:
        if statement is not None:
            return self._revision(account, values[item.day], statement)
        if item.refund is not None:
            credit, _, debit = refund_pair(list(values.values()), item)
            assigned = sum(
                refund_pair(list(values.values()), other)[0].withholding
                for other in active
                if other.withholding == item.withholding
                and other.number != item.replaces
            )
            if assigned + credit.withholding > -debit.withholding:
                message = 'confirmed refunds exceed the original withholding'
                raise BackfillError(message)
            return None, tax_evidence(credit, debit)
        self._check_exception(account, item, values, active)
        return None, None

    def confirm_paper(
        self,
        account: str,
        item: PaperException,
        *,
        statement: DailyValue | None = None,
        backup: Path | None = None,
    ) -> bool:
        """Keep all versions. Only an explicit replacement may change a prior decision."""
        if (
            sum(
                (
                    item.adjustment_id is not None,
                    item.refund is not None,
                    statement is not None,
                )
            )
            != 1
            or not item.reason.strip()
            or not item.reason.isprintable()
        ):
            message = 'name one exception with a nonempty single-line reason'
            raise BackfillError(message)
        with self._paper_write(backup):
            values = self.daily_values(account)
            if item.day not in values or values[item.day].generated is None:
                message = 'backfill the day before confirming an exception'
                raise BackfillError(message)
            active = [
                old for old in self.paper_exceptions(account) if not old.superseded_by
            ]
            prior = next(
                (
                    old
                    for old in active
                    if old.adjustment_id == item.adjustment_id
                    and old.refund == item.refund
                    and (item.adjustment_id or old.day == item.day)
                ),
                None,
            )
            if (
                prior
                and prior.reason == item.reason
                and prior.day == item.day
                and prior.cash == item.cash
                and prior.withholding == item.withholding
                and statement is None
                and item.replaces in (None, prior.replaces)
            ):
                return False
            if prior and statement is not None and item.replaces is None:
                item = replace(item, replaces=prior.number)
            if item.replaces != (prior.number if prior else None):
                message = (
                    'use --replace with the active confirmation number for this item'
                )
                raise BackfillError(message)
            payload = self._review_item(account, item, statement, values, active)
            if payload is None:
                return False
            self._db.execute(
                'INSERT INTO paper_exception (account,day,recorded_at,reason,adjustment_id,cash,prior_statement,revised_statement,replaces,refund,withholding) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (
                    account,
                    item.day.isoformat(),
                    _moment('confirmed', item.at),
                    item.reason,
                    item.adjustment_id,
                    str(item.cash),
                    *payload,
                    item.replaces,
                    item.refund,
                    item.withholding,
                ),
            )
        return True

    def _revise_statement(
        self, account: str, value: DailyValue, capital: Decimal
    ) -> None:
        key = (account, value.day.isoformat())
        contracts = value.ex_contracts
        self._db.execute(
            'UPDATE paper_day SET opening=?,nav=?,cash=?,stock=?,commissions=?,dividends=?,withholding=?,'
            'flows=?,interest=?,dividend_change=?,interest_change=?,ex_contracts=? WHERE account=? AND day=?',
            (
                str(value.opening),
                str(value.nav),
                str(value.cash),
                str(value.stock),
                str(value.commissions),
                str(value.dividends),
                str(value.withholding),
                str(value.flows),
                str(value.interest),
                str(value.dividend_change),
                str(value.interest_change),
                None if contracts is None else ' '.join(map(str, sorted(contracts))),
                *key,
            ),
        )
        available = min(value.opening, value.limit or capital)
        self._db.execute(
            'UPDATE paper_cap SET capital=? WHERE account=? AND day=?',
            (_amount('capital', available), *key),
        )
        self._db.execute('DELETE FROM paper_income WHERE account=? AND day=?', key)
        self._db.execute('DELETE FROM paper_commission WHERE account=? AND day=?', key)
        self._db.execute('DELETE FROM paper_transfer WHERE account=? AND day=?', key)
        self._db.execute('DELETE FROM paper_validation WHERE account=? AND day=?', key)
        self._write_details(account, value, capital)

    def record_paper_job(
        self, account: str, job: PaperJob, *, backup: Path | None = None
    ) -> None:
        """Append an outcome after the scheduler has made its retry decision."""
        with self._paper_write(backup) if backup is not None else self._transaction():
            self._db.execute(
                'INSERT INTO paper_job VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    account,
                    job.job,
                    _day('day', job.day),
                    _moment('start', job.started),
                    _moment('finish', job.finished),
                    job.succeeded,
                    job.delayed,
                    job.config_hash,
                ),
            )

    def paper_jobs(self, account: str) -> list[PaperJob]:
        """Return attempts in start order. Old ledgers have no history."""
        if self.version() == 1:
            return []
        return [
            PaperJob(
                job,
                date.fromisoformat(day),
                datetime.fromisoformat(start),
                datetime.fromisoformat(end),
                bool(success),
                bool(delay),
                digest,
            )
            for _, job, day, start, end, success, delay, digest in self._db.execute(
                'SELECT * FROM paper_job WHERE account = ? ORDER BY started', (account,)
            )
        ]

    # Batches.

    def account_is_blocked(self, account: str) -> bool:
        """Tell whether the account may not start or send a batch.

        It may not while one of its orders is unfinished or one of its
        reconciliation differences is open.
        """
        blocks = self.blocks(account)
        return bool(blocks.unfinished_orders or blocks.open_differences)

    def blocks(self, account: str) -> Blocks:
        """Count what keeps a run from a new batch for the account.

        A run and the `status` command both judge by this, so they cannot
        come to say different things.
        """
        return Blocks(
            len(self.unfinished_orders(account)),
            len(self.open_differences(account)),
            self.kill_switch_is_set(account),
        )

    def _require_free(self, account: str) -> None:
        """Refuse to go on while the account is blocked."""
        if self.account_is_blocked(account):
            message = f'account {account} has an unfinished order or an open difference'
            raise LedgerError(message)

    def create_batch(self, new: NewBatch, *, at: datetime) -> None:
        """Record a new batch as `prepared`, with its targets and its orders.

        The targets, their prices, the capital and the orders are what the
        owner approves; they never change afterwards. Refused while the
        account is blocked: one unfinished batch per account.

        A batch without an order ends at once as `no_orders`, and the
        evaluation stays on record. Blocked orders are not stored, so this
        includes a batch whose orders were all blocked.
        """
        moment = _moment('at', at)
        batch_row = (
            _text('batch_id', new.batch_id),
            _text('account', new.account),
            BatchState.PREPARED,
            _flag('manual', new.manual),
            _day('evaluation_day', new.evaluation_day),
            _day('fill_session', new.fill_session),
            _moment('cutoff', new.cutoff),
            _amount('capital', new.capital),
            _count('config_version', new.config_version, minimum=1),
            _text('config_hash', new.config_hash),
            None,
        )
        if not new.evaluation_day < new.fill_session:
            message = 'the fill session must be after the evaluation day'
            raise LedgerError(message)
        target_rows = [
            (
                new.batch_id,
                _text('strategy_id', target.strategy_id),
                _count('contract_id', target.contract_id, minimum=1),
                _count('target quantity', target.quantity, minimum=0),
                _amount('target price', target.price),
            )
            for target in new.targets
        ]
        order_rows = [
            (
                _text('client_order_id', item.client_order_id),
                new.batch_id,
                _count('contract_id', item.order.contract_id, minimum=1),
                Side(item.order.side),
                _count('quantity', item.order.quantity, minimum=1),
                *_terms(item.terms),
            )
            for item in new.orders
        ]
        snapshot_rows = [
            (
                new.batch_id,
                _count('contract_id', used.contract_id, minimum=1),
                _name('series', used.series),
                _text('snapshot name', used.name),
            )
            for used in new.snapshots
        ]
        note = _note(new.note)
        with self._transaction():
            self._require_free(new.account)
            try:
                self._db.execute(
                    'INSERT INTO batch VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    batch_row,
                )
                self._db.executemany(
                    'INSERT INTO target VALUES (?, ?, ?, ?, ?)', target_rows
                )
                self._db.executemany(
                    'INSERT INTO batch_snapshot VALUES (?, ?, ?, ?)', snapshot_rows
                )
                self._db.executemany(
                    'INSERT INTO "order" VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, NULL, NULL)',
                    order_rows,
                )
            except sqlite3.IntegrityError as error:
                message = (
                    f'batch {new.batch_id} cannot be stored: {error}. If the batch id '
                    'exists already, another account may be using the same label'
                )
                raise LedgerError(message) from error
            self._db.execute(
                'INSERT INTO batch_event VALUES (?, ?, ?, ?)',
                (new.batch_id, moment, BatchState.PREPARED, note),
            )
            if not order_rows:
                self._set_batch_state(
                    self.batch(new.batch_id), BatchState.NO_ORDERS, moment, ''
                )

    def batch(self, batch_id: str) -> BatchRecord:
        """Return one batch."""
        row = self._db.execute(
            'SELECT * FROM batch WHERE batch_id = ?', (_text('batch_id', batch_id),)
        ).fetchone()
        if row is None:
            message = f'no batch {batch_id}'
            raise LedgerError(message)
        return _batch_record(row)

    def batches(self, account: str, state: BatchState) -> list[BatchRecord]:
        """Return the account's batches in one state, oldest first."""
        rows = self._db.execute(
            'SELECT * FROM batch WHERE account = ? AND state = ? ORDER BY rowid',
            (_text('account', account), BatchState(state)),
        ).fetchall()
        return [_batch_record(row) for row in rows]

    def batches_on(self, account: str, evaluation_day: date) -> list[BatchRecord]:
        """Return the account's batches for one evaluation day, oldest first."""
        rows = self._db.execute(
            'SELECT * FROM batch WHERE account = ? AND evaluation_day = ? ORDER BY rowid',
            (_text('account', account), _day('evaluation_day', evaluation_day)),
        ).fetchall()
        return [_batch_record(row) for row in rows]

    def next_batch_number(self, account: str, evaluation_day: date) -> int:
        """Return the number for the account's next batch of an evaluation day, from 1.

        The caller holds the account's run lock, so no other run asks at the
        same time; a number given twice would fail when the batch is stored.
        """
        return len(self.batches_on(account, evaluation_day)) + 1

    def snapshots(self, batch_id: str) -> list[SnapshotUse]:
        """Return the price snapshots a batch was computed from."""
        self.batch(batch_id)
        rows = self._db.execute(
            'SELECT contract_id, series, name FROM batch_snapshot WHERE batch_id = ? '
            'ORDER BY rowid',
            (batch_id,),
        ).fetchall()
        return [SnapshotUse(*row) for row in rows]

    def mark_flex_compared(self, batch_id: str, outcome: str, *, at: datetime) -> None:
        """Record that a closed batch no longer owes its comparison with the Flex query.

        `outcome` says why: the fills were compared, there was nothing to
        compare, or the comparison was waived and on what ground. It goes
        into the batch's events. The time may not be before the batch's last
        event.
        """
        moment, outcome = _moment('at', at), _text('outcome', outcome)
        with self._transaction():
            batch = self.batch(batch_id)
            if (
                batch.state is not BatchState.CLOSED
                or batch.flex_compared_at is not None
            ):
                message = f'batch {batch_id} is {batch.state} or was already compared'
                raise LedgerError(message)
            if at < self.batch_events(batch_id)[-1].at:
                message = f'batch {batch_id} cannot have been compared before it closed'
                raise LedgerError(message)
            self._db.execute(
                'UPDATE batch SET flex_compared_at = ? WHERE batch_id = ?',
                (moment, batch_id),
            )
            self._db.execute(
                'INSERT INTO batch_event VALUES (?, ?, ?, ?)',
                (batch_id, moment, batch.state, f'flex: {outcome}'),
            )

    def batches_owing_flex(self, account: str) -> list[BatchRecord]:
        """Return the account's closed batches whose Flex comparison is still owed."""
        return [
            batch
            for batch in self.batches(account, BatchState.CLOSED)
            if batch.flex_compared_at is None
        ]

    def targets(self, batch_id: str) -> list[Target]:
        """Return the targets a batch was prepared from."""
        self.batch(batch_id)
        rows = self._db.execute(
            'SELECT strategy_id, contract_id, quantity, price FROM target '
            'WHERE batch_id = ? ORDER BY rowid',
            (batch_id,),
        ).fetchall()
        return [Target(row[0], row[1], row[2], Decimal(row[3])) for row in rows]

    def batch_events(self, batch_id: str) -> list[BatchEvent]:
        """Return a batch's recorded states, oldest first."""
        self.batch(batch_id)
        rows = self._db.execute(
            'SELECT at, state, note FROM batch_event WHERE batch_id = ? ORDER BY rowid',
            (batch_id,),
        ).fetchall()
        return [
            BatchEvent(datetime.fromisoformat(row[0]), BatchState(row[1]), row[2])
            for row in rows
        ]

    def note_on_batch(self, batch_id: str, note: str, *, at: datetime) -> None:
        """Add a note to a batch's events; its state stays as it is.

        The time may be before the last event's when the clock went back; the
        note is then stored with that event's time, so the order holds.
        """
        _moment('at', at)
        note = _text('note', note)
        with self._transaction():
            batch = self.batch(batch_id)
            last = self.batch_events(batch_id)[-1].at
            self._db.execute(
                'INSERT INTO batch_event VALUES (?, ?, ?, ?)',
                (batch_id, _moment('at', max(at, last)), batch.state, note),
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

        `sent`, `closed` and `no_orders` are set by `plan_orders`,
        `close_batch` and `create_batch`, because each depends on the
        batch's orders.
        """
        new = BatchState(new)
        if new in {BatchState.SENT, BatchState.CLOSED, BatchState.NO_ORDERS}:
            message = f'a batch becomes {new} through create_batch, plan_orders or close_batch'
            raise LedgerError(message)
        moment, note = _moment('at', at), _note(note)
        with self._transaction():
            self._set_batch_state(self.batch(batch_id), new, moment, note)

    def plan_orders(self, batch_id: str, *, at: datetime) -> None:
        """Mark an approved batch's orders as `planned` and the batch as `sent`.

        Both happen together or not at all. Refused at or after the batch's
        cutoff, while the account's kill switch is set, and while another
        order on the account is unfinished. A batch without an order ends as
        `no_orders` when it is prepared; should one be approved all the same,
        it is refused here.
        """
        moment = _moment('at', at)
        with self._transaction():
            batch = self.batch(batch_id)
            check_batch_transition(batch.state, BatchState.SENT)
            orders = self.orders(batch_id)
            if not orders:
                message = f'batch {batch_id} has no order to send'
                raise LedgerError(message)
            if at >= batch.cutoff:
                message = (
                    f'batch {batch_id} is past its cutoff of {batch.cutoff.isoformat()}'
                )
                raise LedgerError(message)
            if self.kill_switch_is_set(batch.account):
                message = f'the kill switch of account {batch.account} is set'
                raise LedgerError(message)
            self._require_free(batch.account)
            self._set_batch_state(batch, BatchState.SENT, moment, '')
            self._db.execute(
                'UPDATE "order" SET state = ? WHERE batch_id = ?',
                (OrderState.PLANNED, batch_id),
            )
            self._db.executemany(
                'INSERT INTO order_event VALUES (?, ?, ?, ?, 0, ?)',
                [
                    (
                        record.client_order_id,
                        moment,
                        Source.SUBMITTING_RUN,
                        OrderState.PLANNED,
                        '',
                    )
                    for record in orders
                ],
            )

    def close_batch(self, batch_id: str, *, at: datetime) -> bool:
        """Close a sent batch if it is finished, and tell whether it was closed.

        It is finished when every order is final and the account has no open
        reconciliation difference. A batch that is not `sent` is an error.
        """
        moment = _moment('at', at)
        with self._transaction():
            batch = self.batch(batch_id)
            check_batch_transition(batch.state, BatchState.CLOSED)
            states = [
                record.state
                for record in self.orders(batch_id)
                if record.state is not None
            ]
            if not batch_can_close(
                states, open_difference=bool(self.open_differences(batch.account))
            ):
                return False
            self._set_batch_state(batch, BatchState.CLOSED, moment, '')
            return True

    # Orders.

    def order(self, client_order_id: str) -> OrderRecord:
        """Return one order."""
        row = self._db.execute(
            'SELECT * FROM "order" WHERE client_order_id = ?',
            (_text('client_order_id', client_order_id),),
        ).fetchone()
        if row is None:
            message = f'no order {client_order_id}'
            raise LedgerError(message)
        return _order_record(row)

    def orders(self, batch_id: str) -> list[OrderRecord]:
        """Return a batch's orders in the order they were given."""
        self.batch(batch_id)
        rows = self._db.execute(
            'SELECT * FROM "order" WHERE batch_id = ? ORDER BY rowid',
            (batch_id,),
        ).fetchall()
        return [_order_record(row) for row in rows]

    def account_orders(self, account: str) -> list[OrderRecord]:
        """Return every order of the account, sent or not, oldest first."""
        rows = self._db.execute(
            'SELECT * FROM "order" WHERE batch_id IN '
            '(SELECT batch_id FROM batch WHERE account = ?) ORDER BY rowid',
            (_text('account', account),),
        ).fetchall()
        return [_order_record(row) for row in rows]

    def unfinished_orders(self, account: str) -> list[OrderRecord]:
        """Return the account's planned orders that are not final, oldest first."""
        return [
            record
            for record in self.account_orders(account)
            if record.state in UNFINISHED_ORDER_STATES
        ]

    def order_events(self, client_order_id: str) -> list[OrderEvent]:
        """Return an order's recorded changes, oldest first."""
        self.order(client_order_id)
        rows = self._db.execute(
            'SELECT at, source, state, filled_quantity, note FROM order_event '
            'WHERE client_order_id = ? ORDER BY rowid',
            (client_order_id,),
        ).fetchall()
        return [
            OrderEvent(
                datetime.fromisoformat(row[0]),
                Source(row[1]),
                OrderState(row[2]),
                row[3],
                row[4],
            )
            for row in rows
        ]

    def _store_ids(self, record: OrderRecord, ids: IbIds) -> None:
        """Write checked IB ids; the caller holds the transaction."""
        client_id = _count('client_id', ids.client_id, minimum=0)
        venue_order_id = _text('venue_order_id', ids.venue_order_id)
        if record.state is None:
            message = f'order {record.client_order_id} has not been sent'
            raise LedgerError(message)
        if record.client_id not in {None, client_id}:
            message = (
                f'order {record.client_order_id} was sent by client id '
                f'{record.client_id}, not {client_id}'
            )
            raise LedgerError(message)
        held = record.venue_order_id
        to_perm_id = venue_order_id.startswith(_PERM_PREFIX)
        if (
            held is not None
            and held != venue_order_id
            and (held.startswith(_PERM_PREFIX) or not to_perm_id)
        ):
            message = (
                f'order {record.client_order_id} already has {held}; '
                f'{venue_order_id} needs an owner resolution'
            )
            raise LedgerError(message)
        self._db.execute(
            'UPDATE "order" SET client_id = ?, venue_order_id = ? WHERE client_order_id = ?',
            (client_id, venue_order_id, record.client_order_id),
        )

    def set_order_state(
        self, client_order_id: str, update: OrderUpdate, *, at: datetime
    ) -> None:
        """Record an order's state and filled quantity, if the state model allows.

        The filled quantity never goes down and must be possible in the
        state: none before an order works, all of it exactly when `filled`.
        An owner resolution needs its evidence in the note.
        """
        new, source = OrderState(update.state), Source(update.source)
        filled, note = (
            _count('filled_quantity', update.filled_quantity, minimum=0),
            _note(update.note),
        )
        moment = _moment('at', at)
        if source is Source.OWNER and not note.strip():
            message = 'an owner resolution needs its evidence in the note'
            raise LedgerError(message)
        with self._transaction():
            record = self.order(client_order_id)
            if record.state is None:
                message = f'order {client_order_id} has not been sent'
                raise LedgerError(message)
            check_order_transition(record.state, new, source)
            quantity = record.order.quantity
            if not record.filled_quantity <= filled <= quantity or not _filled_fits(
                new, filled, quantity
            ):
                message = (
                    f'order {client_order_id} has {record.filled_quantity} of {quantity} '
                    f'filled; it cannot be {new} with {filled}'
                )
                raise LedgerError(message)
            if update.ids is not None:
                self._store_ids(record, update.ids)
                note = f'{_ids_note(update.ids)} {note}'.strip()
            self._db.execute(
                'UPDATE "order" SET state = ?, filled_quantity = ? WHERE client_order_id = ?',
                (new, filled, client_order_id),
            )
            self._db.execute(
                'INSERT INTO order_event VALUES (?, ?, ?, ?, ?, ?)',
                (client_order_id, moment, source, new, filled, note),
            )

    def record_ib_ids(self, client_order_id: str, ids: IbIds, *, at: datetime) -> None:
        """Store the client id and the venue order id of an order that was sent.

        IB's order id gives way to `PERM-<permId>` once IB assigns one. The
        client id never changes, and neither does a `permId`: a second one
        under the same order is a case for the owner (design 4.1).
        """
        moment = _moment('at', at)
        with self._transaction():
            record = self.order(client_order_id)
            self._store_ids(record, ids)
            self._db.execute(
                'INSERT INTO order_event VALUES (?, ?, ?, ?, ?, ?)',
                (
                    client_order_id,
                    moment,
                    Source.IB_RECORD,
                    record.state,
                    record.filled_quantity,
                    _ids_note(ids),
                ),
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
                message = f'order {client_order_id} is not working: {record.state}'
                raise LedgerError(message)
            self._db.execute(
                'UPDATE "order" SET cancel_requested_at = '
                'coalesce(cancel_requested_at, ?) WHERE client_order_id = ?',
                (moment, client_order_id),
            )

    # Fills.

    def record_fill(self, fill: Fill) -> bool:
        """Store one execution of an order that was sent, and tell whether it was new.

        Storing the same execution again changes nothing. The same execution
        id with other contents is refused: IB sends a correction under a new
        execution id. Fills are evidence and are stored as IB gives them,
        even beyond the order's quantity; recovery judges them.
        """
        row = (
            _text('execution_id', fill.execution_id),
            _text('client_order_id', fill.client_order_id),
            _count('contract_id', fill.contract_id, minimum=1),
            _count('quantity', fill.quantity, minimum=1),
            _amount('price', fill.price),
            _moment('at', fill.at),
            _text('origin', fill.origin),
        )
        with self._transaction():
            if self.order(fill.client_order_id).state is None:
                message = f'order {fill.client_order_id} has not been sent'
                raise LedgerError(message)
            stored = self._db.execute(
                'SELECT client_order_id, contract_id, quantity, price, at FROM fill '
                'WHERE execution_id = ?',
                (fill.execution_id,),
            ).fetchone()
            if stored is None:
                self._db.execute('INSERT INTO fill VALUES (?, ?, ?, ?, ?, ?, ?)', row)
                return True
            if (*stored[:3], Decimal(stored[3]), stored[4]) != (
                *row[1:4],
                fill.price,
                row[5],
            ):
                message = f'execution {fill.execution_id} is stored with other contents'
                raise LedgerError(message)
            return False

    def fills(self, client_order_id: str) -> list[Fill]:
        """Return an order's stored executions, oldest first.

        Revisions of one execution are all here; the fill merge picks one.
        """
        self.order(client_order_id)
        rows = self._db.execute(
            'SELECT execution_id, client_order_id, contract_id, quantity, price, at, origin '
            'FROM fill WHERE client_order_id = ? ORDER BY at, execution_id',
            (client_order_id,),
        ).fetchall()
        return [
            Fill(
                row[0],
                row[1],
                row[2],
                row[3],
                Decimal(row[4]),
                datetime.fromisoformat(row[5]),
                row[6],
            )
            for row in rows
        ]

    # Adjustment events and reconciliation differences.

    @staticmethod
    def _adjustment_row(adjustment: Adjustment) -> tuple[object, ...]:
        """Check an adjustment event and return its row."""
        if (adjustment.contract_id is None) != (adjustment.quantity is None):
            message = (
                'an adjustment has both an instrument and a share change, or neither'
            )
            raise LedgerError(message)
        contract_id, quantity = adjustment.contract_id, adjustment.quantity
        return (
            _text('account', adjustment.account),
            _moment('at', adjustment.at),
            AdjustmentSource(adjustment.source),
            _text('kind', adjustment.kind),
            None
            if contract_id is None
            else _count('contract_id', contract_id, minimum=1),
            None
            if quantity is None
            else _count('quantity', quantity, minimum=-_MAX_INTEGER),
            _text('evidence', adjustment.evidence),
            _note(adjustment.note),
        )

    def _insert_adjustment(self, row: tuple[object, ...]) -> int:
        """Store one checked row inside the caller's transaction."""
        cursor = self._db.execute(
            'INSERT INTO adjustment (account, at, source, kind, contract_id, quantity, '
            'evidence, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            row,
        )
        return _count('adjustment_id', cursor.lastrowid, minimum=1)

    def record_adjustment(self, adjustment: Adjustment) -> int:
        """Store an adjustment event and return its number.

        A share change needs its instrument, and an instrument needs a share
        change. Every adjustment needs an evidence reference.
        """
        row = self._adjustment_row(adjustment)
        with self._transaction():
            return self._insert_adjustment(row)

    def record_adjustments(
        self, adjustments: Sequence[Adjustment], closes: Sequence[int], *, at: datetime
    ) -> list[int]:
        """Store adjustment events and close differences, all or nothing.

        The events are of one account, and each difference named is an open
        one of that account; it is closed with the first event, which the
        others follow by number. Returns the events' numbers.
        """
        rows = [self._adjustment_row(adjustment) for adjustment in adjustments]
        if not rows or len({row[0] for row in rows}) != 1:
            message = 'adjustments recorded together are one or more of one account'
            raise LedgerError(message)
        moment = _moment('at', at)
        numbers = [_count('difference_id', number, minimum=1) for number in closes]
        if len(set(numbers)) != len(numbers):
            message = 'a difference is named twice'
            raise LedgerError(message)
        with self._transaction():
            recorded = [self._insert_adjustment(row) for row in rows]
            for number in numbers:
                self._close_difference(number, recorded[0], moment)
        return recorded

    def adjustments(self, account: str) -> list[Adjustment]:
        """Return the account's adjustment events in the order they were recorded."""
        rows = self._db.execute(
            'SELECT account, at, source, kind, contract_id, quantity, evidence, note '
            'FROM adjustment WHERE account = ? ORDER BY adjustment_id',
            (_text('account', account),),
        ).fetchall()
        return [
            Adjustment(
                row[0],
                datetime.fromisoformat(row[1]),
                AdjustmentSource(row[2]),
                *row[3:],
            )
            for row in rows
        ]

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
        self, difference_id: int, adjustment_id: int, *, at: datetime
    ) -> None:
        """Close an open difference with the adjustment event that explains it.

        The adjustment must be one of the same account.
        """
        moment = _moment('at', at)
        _count('difference_id', difference_id, minimum=1)
        _count('adjustment_id', adjustment_id, minimum=1)
        with self._transaction():
            self._close_difference(difference_id, adjustment_id, moment)

    def _close_difference(
        self, difference_id: int, adjustment_id: int, moment: str
    ) -> None:
        """Close one difference inside the caller's transaction."""
        changed = self._db.execute(
            'UPDATE difference SET closed_at = ?, adjustment_id = ? '
            'WHERE difference_id = ? AND closed_at IS NULL AND account = '
            '(SELECT account FROM adjustment WHERE adjustment_id = ?)',
            (moment, adjustment_id, difference_id, adjustment_id),
        ).rowcount
        if changed != 1:
            message = (
                f'no open difference {difference_id} on the account of '
                f'adjustment {adjustment_id}'
            )
            raise LedgerError(message)

    def open_differences(self, account: str) -> list[Difference]:
        """Return the account's reconciliation differences that are still open."""
        rows = self._db.execute(
            'SELECT difference_id, account, opened_at, description FROM difference '
            'WHERE account = ? AND closed_at IS NULL ORDER BY difference_id',
            (_text('account', account),),
        ).fetchall()
        return [
            Difference(row[0], row[1], datetime.fromisoformat(row[2]), row[3])
            for row in rows
        ]

    # Confirmations of data checks.

    def record_confirmation(self, confirmation: Confirmation) -> None:
        """Store the owner's answer to one question of the data checks."""
        row = (
            _text('account', confirmation.account),
            _moment('at', confirmation.at),
            _name('rule', confirmation.rule),
            None
            if confirmation.series is None
            else _name('series', confirmation.series),
            None if confirmation.day is None else _day('day', confirmation.day),
            _text('question', confirmation.question),
            _flag('confirmed', confirmation.confirmed),
        )
        with self._transaction():
            self._db.execute(
                'INSERT INTO confirmation VALUES (?, ?, ?, ?, ?, ?, ?)', row
            )

    def confirmations(self, account: str) -> list[Confirmation]:
        """Return the account's stored answers, oldest first."""
        rows = self._db.execute(
            'SELECT account, at, rule, series, day, question, confirmed FROM confirmation '
            'WHERE account = ? ORDER BY rowid',
            (_text('account', account),),
        ).fetchall()
        return [
            Confirmation(
                row[0],
                datetime.fromisoformat(row[1]),
                row[2],
                row[3],
                None if row[4] is None else date.fromisoformat(row[4]),
                row[5],
                bool(row[6]),
            )
            for row in rows
        ]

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

    def kill_switch_mark(self, account: str) -> int:
        """Return a mark of the account's last kill-switch record, 0 without one.

        A clearing hands it back to `clear_kill_switch`, which then clears
        only if no record was written since.
        """
        row = self._db.execute(
            'SELECT COALESCE(MAX(rowid), 0) FROM kill_switch_event WHERE account = ?',
            (_text('account', account),),
        ).fetchone()
        return int(row[0])

    def clear_kill_switch(
        self, account: str, *, mark: int, reason: str, at: datetime
    ) -> bool:
        """Clear the account's kill switch unless a record was written since `mark`.

        The look and the record are one write transaction. A kill switch that
        was set again while a clearing checked the account is thereby kept:
        nothing is recorded and the answer is False.
        """
        row = (
            _text('account', account),
            _moment('at', at),
            _flag('is_set', False),  # noqa: FBT003 - the record's own field
            _text('reason', reason),
        )
        with self._transaction():
            if self.kill_switch_mark(account) != mark:
                return False
            self._db.execute('INSERT INTO kill_switch_event VALUES (?, ?, ?, ?)', row)
        return True

    def kill_switch_is_set(self, account: str) -> bool:
        """Tell whether the account's kill switch is set; the last record written decides."""
        row = self._db.execute(
            'SELECT is_set FROM kill_switch_event WHERE account = ? '
            'ORDER BY rowid DESC LIMIT 1',
            (_text('account', account),),
        ).fetchone()
        return row is not None and bool(row[0])
