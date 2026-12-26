"""The ledger of the `instructions` command: a SQLite file of its own (design section 4.11).

It holds every instruction as it was first read, the events of each, and the
files that were refused. Rows are only ever added; the file itself refuses to
change, remove or replace one, whichever program asks. An instruction gets one
opening event, `claimed`, `skipped` or `expired`, one opening order and one
closing order, and the file refuses a second of each. An order is written in
the transaction that checks it for the last time, right before it leaves, so a
crash can lose an order but not repeat it. The one row that changes is the
latest moment the ledger has seen, which only moves forward; a person can start
a new count with a reason, and the former one stays.
"""

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self
lazy from collections.abc import Callable, Generator

from quant_trading.common.records import Fill
from quant_trading.instruction_broker.port import Timing
from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits, opening_refusal
from quant_trading.instructions.records import (
    STATES,
    Commission,
    Event,
    Issue,
    Kind,
    NewOrder,
    OrderRecord,
    Role,
    Step,
    StepRecord,
    Why,
)
from quant_trading.orders.fills import merge_fills
from quant_trading.orders.planning import Side
from quant_trading.run.report import eastern

SCHEMA_VERSION = 3
_BUSY_SECONDS = 5.0

type Refusal = Callable[[datetime], str]
"""Says why an order must not leave at a moment, or returns an empty string."""


class Purpose(StrEnum):
    """What a ledger file is for. One file never serves both."""

    DRY_RUN = 'dry run'
    SEND = 'send'


class Switch(StrEnum):
    """What a person told the command to do until further notice."""

    OFF = 'off'
    HALT = 'halt'
    """Open nothing and cancel openings."""


def _listed(values: type[StrEnum]) -> str:
    """Return the SQL list of an enumeration's values."""
    return ', '.join(f"'{value}'" for value in values)


_OPENING = "'claimed', 'skipped', 'expired'"
_EVENT_TAKEN = (
    'event_id = NEW.event_id OR (instruction_id = NEW.instruction_id AND '  # noqa: S608 - constants
    f'(kind IN ({_OPENING}) AND NEW.kind IN ({_OPENING}) '
    "OR kind = 'finished' AND NEW.kind = 'finished' AND NOT EXISTS ("
    'SELECT 1 FROM event AS later WHERE later.event_id > event.event_id '
    "AND later.instruction_id = event.instruction_id AND later.kind = 'left')))"
)
_TABLES = (
    f"""CREATE TABLE ledger (
    account TEXT PRIMARY KEY,
    purpose TEXT NOT NULL CHECK (purpose IN ({_listed(Purpose)}))
) STRICT, WITHOUT ROWID""",
    """CREATE TABLE clock (
    era INTEGER PRIMARY KEY CHECK (era > 0),
    latest TEXT NOT NULL,
    reason TEXT NOT NULL
) STRICT""",
    f"""CREATE TABLE switch (
    switch_id INTEGER PRIMARY KEY CHECK (switch_id > 0),
    at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ({_listed(Switch)})),
    reason TEXT NOT NULL
) STRICT""",
    """CREATE TABLE issue (
    issue_id INTEGER PRIMARY KEY CHECK (issue_id > 0),
    at TEXT NOT NULL,
    key TEXT NOT NULL,
    detail TEXT NOT NULL,
    for_person INTEGER NOT NULL CHECK (for_person IN (0, 1)),
    open INTEGER NOT NULL CHECK (open IN (0, 1))
) STRICT""",
    """CREATE TABLE said (
    said_id INTEGER PRIMARY KEY CHECK (said_id > 0),
    at TEXT NOT NULL,
    command TEXT NOT NULL,
    subject TEXT NOT NULL,
    reason TEXT NOT NULL
) STRICT""",
    """CREATE TABLE instruction (
    instruction_id TEXT PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    content TEXT NOT NULL
) STRICT, WITHOUT ROWID""",
    f"""CREATE TABLE event (
    event_id INTEGER PRIMARY KEY CHECK (event_id > 0),
    instruction_id TEXT NOT NULL REFERENCES instruction,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ({_listed(Kind)})),
    note TEXT NOT NULL
) STRICT""",
    f"""CREATE UNIQUE INDEX one_opening ON event (instruction_id)
    WHERE kind IN ({_OPENING})""",
    f"""CREATE TABLE sent (
    order_ref TEXT PRIMARY KEY,
    instruction_id TEXT NOT NULL REFERENCES instruction,
    role TEXT NOT NULL CHECK (role IN ({_listed(Role)})),
    side TEXT NOT NULL CHECK (side IN ({_listed(Side)})),
    shares INTEGER NOT NULL CHECK (shares > 0),
    timing TEXT NOT NULL CHECK (timing IN ({_listed(Timing)})),
    contract_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    at TEXT NOT NULL
) STRICT, WITHOUT ROWID""",
    """CREATE UNIQUE INDEX one_opening_order ON sent (instruction_id)
    WHERE role = 'open'""",
    """CREATE UNIQUE INDEX one_closing_order ON sent (instruction_id)
    WHERE role = 'close'""",
    """CREATE TABLE permanent (
    order_ref TEXT PRIMARY KEY REFERENCES sent,
    perm_id INTEGER NOT NULL UNIQUE CHECK (perm_id > 0)
) STRICT, WITHOUT ROWID""",
    f"""CREATE TABLE step (
    step_id INTEGER PRIMARY KEY CHECK (step_id > 0),
    order_ref TEXT NOT NULL REFERENCES sent,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ({_listed(Step)})),
    shares INTEGER,
    note TEXT NOT NULL
) STRICT""",
    """CREATE TABLE fill (
    execution_id TEXT PRIMARY KEY,
    order_ref TEXT NOT NULL REFERENCES sent,
    shares INTEGER NOT NULL CHECK (shares > 0),
    price TEXT NOT NULL,
    at TEXT NOT NULL
) STRICT, WITHOUT ROWID""",
    """CREATE TABLE commission (
    execution_id TEXT PRIMARY KEY REFERENCES fill,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL
) STRICT, WITHOUT ROWID""",
    """CREATE TABLE refusal (
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (name, sha256)
) STRICT, WITHOUT ROWID""",
)
_TAKEN = {
    'ledger': 'true',
    'clock': 'era >= NEW.era',
    'switch': 'switch_id = NEW.switch_id',
    'issue': 'issue_id = NEW.issue_id',
    'said': 'said_id = NEW.said_id',
    'instruction': 'instruction_id = NEW.instruction_id',
    'event': _EVENT_TAKEN,
    'sent': (
        'order_ref = NEW.order_ref OR (instruction_id = NEW.instruction_id '
        "AND role = NEW.role AND role IN ('open', 'close'))"
    ),
    'permanent': 'order_ref = NEW.order_ref OR perm_id = NEW.perm_id',
    'step': 'step_id = NEW.step_id',
    'fill': 'execution_id = NEW.execution_id',
    'commission': 'execution_id = NEW.execution_id',
    'refusal': 'name = NEW.name AND sha256 = NEW.sha256',
}
"""The rows of each table that stand in the way of a new one."""
_SCHEMA = (
    *_TABLES,
    *(
        f"""CREATE TRIGGER {table}_DELETE BEFORE DELETE ON {table}
    BEGIN SELECT RAISE(ABORT, 'rows are only added'); END"""
        for table in _TAKEN
    ),
    *(
        f"""CREATE TRIGGER {table}_UPDATE BEFORE UPDATE ON {table}
    BEGIN SELECT RAISE(ABORT, 'rows are only added'); END"""
        for table in _TAKEN
        if table != 'clock'
    ),
    """CREATE TRIGGER clock_UPDATE BEFORE UPDATE ON clock
    WHEN NEW.latest < OLD.latest OR NEW.era <> OLD.era OR NEW.reason <> OLD.reason
    BEGIN SELECT RAISE(ABORT, 'the clock only moves forward'); END""",
    # INSERT OR REPLACE removes the row in its way without a DELETE trigger, so
    # each table looks for such a row before the insert.
    *(
        f"""CREATE TRIGGER {table}_INSERT BEFORE INSERT ON {table}
    WHEN EXISTS (SELECT 1 FROM {table} WHERE {taken})
    BEGIN SELECT RAISE(ABORT, 'the row exists'); END"""  # noqa: S608 - constants
        for table, taken in _TAKEN.items()
    ),
)


class InstructionLedgerError(ValueError):
    """The file is not this command's ledger, or refuses what was asked of it."""


class MissingLedgerError(InstructionLedgerError):
    """There is no ledger for sending, and nobody said that this is the first run."""

    def __init__(self) -> None:
        """Say what to look at before a new one is made."""
        super().__init__(
            'there is no ledger for sending; restore it from a backup, or use '
            '--first-run if no instruction was ever sent from this account'
        )


class ClockWentBackError(InstructionLedgerError):
    """The clock is behind a moment the ledger has seen; nothing was recorded."""


class Offer(StrEnum):
    """What a file's content is to the ledger."""

    NEW = 'new'
    KNOWN = 'known'
    CHANGED = 'changed'


def _moment(value: datetime) -> str:
    if value.utcoffset() is None:
        message = 'an event needs a time with a time zone'
        raise ValueError(message)
    return value.astimezone(UTC).isoformat(timespec='microseconds')


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None, timeout=_BUSY_SECONDS)
    try:
        connection.execute('PRAGMA foreign_keys = ON')
        connection.execute('PRAGMA synchronous = FULL')
    except BaseException:
        connection.close()
        raise
    return connection


class InstructionLedger:
    """One open ledger file of one account."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Wrap a connection that `open` has prepared."""
        self._db = connection
        self._orders: list[OrderRecord] | None = None
        """What `orders` read last, until something is written."""

    @classmethod
    def open(
        cls, path: Path, account: str, purpose: Purpose, *, create: bool = True
    ) -> Self:
        """Open the ledger, creating it when there is no file and `create` is set.

        An empty file is refused: this class never leaves one, so it was a
        ledger. A file with other tables, of another account or for another
        purpose is refused too. None of them is changed. The messages hold
        neither the path nor the account id.
        """
        if not path.exists():
            if not create:
                raise MissingLedgerError
            cls._create(path, account, purpose)
        elif path.stat().st_size == 0:
            message = (
                'the ledger file is empty, so what was decided before is lost; '
                'restore it from a backup before the next pass'
            )
            raise InstructionLedgerError(message)
        ledger = cls(_connect(path))
        try:
            ledger._check(account, purpose)
        except BaseException:
            ledger.close()
            raise
        return ledger

    @classmethod
    def _create(cls, path: Path, account: str, purpose: Purpose) -> None:
        """Write a whole ledger in a new folder beside `path`, then link it there.

        The folder has a name nothing had before, so the draft, its journal
        and the clean-up touch no file of anybody else. A crash before the link
        leaves no file at `path`; one after it leaves a finished ledger. Either
        can leave the folder behind. A file that has appeared at `path` in the
        meantime is not replaced: the link then fails.
        """
        with TemporaryDirectory(prefix='.new-ledger-', dir=path.parent) as folder:
            draft = Path(folder) / 'ledger'
            ledger = cls(_connect(draft))
            try:
                with ledger._transaction():
                    for statement in _SCHEMA:
                        ledger._db.execute(statement)
                    ledger._db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
                    ledger._db.execute(
                        'INSERT INTO ledger VALUES (?, ?)', (account, purpose)
                    )
            finally:
                ledger.close()
            path.hardlink_to(draft)

    def _check(self, account: str, purpose: Purpose) -> None:
        """Refuse a file that is not this version's ledger for the account and purpose."""
        found = self._db.execute(
            'SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid'
        ).fetchall()
        (version,) = self._db.execute('PRAGMA user_version').fetchone()
        if version != SCHEMA_VERSION or [sql for (sql,) in found] != list(_SCHEMA):
            message = 'the file is not a ledger of instructions of this version'
            raise InstructionLedgerError(message)
        rows = self._db.execute('SELECT account, purpose FROM ledger').fetchall()
        if [row[0] for row in rows] != [account]:
            message = 'the ledger belongs to another account'
            raise InstructionLedgerError(message)
        if rows[0][1] != purpose:
            message = f'the ledger is for another purpose: {rows[0][1]}, not {purpose}'
            raise InstructionLedgerError(message)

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
        finally:
            self._orders = None

    def _see(self, now: datetime) -> None:
        """Keep the latest moment seen; the caller holds the transaction."""
        moment = _moment(now)
        row = self._db.execute(
            'SELECT latest, era FROM clock ORDER BY era DESC'
        ).fetchone()
        if row is None:
            self._db.execute("INSERT INTO clock VALUES (1, ?, '')", (moment,))
        elif moment < row[0]:
            latest = eastern(datetime.fromisoformat(row[0]))
            message = (
                f'the clock says {eastern(now)}, which is before {latest}, a moment '
                'this ledger has seen; no opening order is decided until the clock '
                'has caught up'
            )
            raise ClockWentBackError(message)
        else:
            self._db.execute(
                'UPDATE clock SET latest = ? WHERE era = ?', (moment, row[1])
            )

    def observe(self, now: datetime) -> None:
        """Record a reading of the clock, or raise `ClockWentBackError`.

        The ledger remembers the latest reading for every later process. An
        opening order whose time had passed at one reading is then never in
        time at another. A clock that only went back unnoticed, between two
        readings, cannot be told.
        """
        with self._transaction():
            self._see(now)

    def reset_clock(self, now: datetime, reason: str) -> datetime:
        """Start a new count of the clock at `now`; return the moment given up.

        Only for a clock that once ran ahead and is right again. After a real
        step back it would let an opening order be claimed at a time that has
        passed, so a person has to have looked at another clock first.
        """
        with self._transaction():
            row = self._db.execute(
                'SELECT latest, era FROM clock ORDER BY era DESC'
            ).fetchone()
            if row is None or _moment(now) >= row[0]:
                message = 'the clock is not behind anything this ledger has seen'
                raise InstructionLedgerError(message)
            self._db.execute(
                'INSERT INTO clock VALUES (?, ?, ?)', (row[1] + 1, _moment(now), reason)
            )
        return datetime.fromisoformat(row[0])

    def switch(self) -> Switch:
        """Return what a person last told the command to do."""
        row = self._db.execute(
            'SELECT state FROM switch ORDER BY switch_id DESC'
        ).fetchone()
        return Switch.OFF if row is None else Switch(row[0])

    def set_switch(self, state: Switch, reason: str, at: datetime) -> None:
        """Record what a person tells the command to do. A pass under way sees it."""
        with self._transaction():
            self._db.execute(
                'INSERT INTO switch (at, state, reason) VALUES (?, ?, ?)',
                (_moment(at), state, reason),
            )

    def raise_issue(
        self, key: str, at: datetime, detail: str = '', *, for_person: bool = False
    ) -> None:
        """Keep something wrong until it is cleared. Raising it again changes nothing."""
        with self._transaction():
            if key not in self._issues():
                self._add_issue(key, detail, at, for_person=for_person, is_open=True)

    def clear_issue(self, key: str, at: datetime) -> None:
        """Record that evidence, or a person, ended it."""
        with self._transaction():
            known = self._issues().get(key)
            if known is not None:
                self._add_issue(
                    key, known.detail, at, for_person=known.for_person, is_open=False
                )

    def _add_issue(
        self, key: str, detail: str, at: datetime, *, for_person: bool, is_open: bool
    ) -> None:
        self._db.execute(
            'INSERT INTO issue (at, key, detail, for_person, open) '
            'VALUES (?, ?, ?, ?, ?)',
            (_moment(at), key, detail, int(for_person), int(is_open)),
        )

    def _issues(self) -> dict[str, Issue]:
        found: dict[str, Issue] = {}
        rows = self._db.execute(
            'SELECT key, at, detail, for_person, open FROM issue ORDER BY issue_id'
        )
        for key, at, detail, for_person, is_open in rows:
            found.pop(key, None)
            if is_open:
                since = datetime.fromisoformat(at)
                found[key] = Issue(since, detail, bool(for_person))
        return found

    def issues(self) -> dict[str, Issue]:
        """Return what is wrong at present, by key."""
        return self._issues()

    def was_raised(self, key: str) -> bool:
        """Tell whether an issue was ever open."""
        found = self._db.execute('SELECT 1 FROM issue WHERE key = ?', (key,))
        return found.fetchone() is not None

    def raised_since(self, moment: datetime) -> list[tuple[datetime, str]]:
        """Return when which issues began, from a moment on, oldest first."""
        rows = self._db.execute(
            'SELECT at, key FROM issue WHERE open = 1 AND at >= ? ORDER BY issue_id',
            (_moment(moment),),
        )
        return [(datetime.fromisoformat(at), key) for at, key in rows]

    def issue_times(self, key: str) -> list[tuple[datetime, datetime | None]]:
        """Return from when to when an issue was open; the last end can be missing."""
        rows = self._db.execute(
            'SELECT at, open FROM issue WHERE key = ? ORDER BY issue_id', (key,)
        )
        spans: list[tuple[datetime, datetime | None]] = []
        for at, is_open in rows:
            moment = datetime.fromisoformat(at)
            running = bool(spans) and spans[-1][1] is None
            if is_open and not running:
                spans.append((moment, None))
            elif not is_open and running:
                spans[-1] = (spans[-1][0], moment)
        return spans

    def say(self, command: str, subject: str, reason: str, at: datetime) -> None:
        """Keep what a person gave as the reason for a command."""
        with self._transaction():
            self._say(command, subject, reason, at)

    def _say(self, command: str, subject: str, reason: str, at: datetime) -> None:
        self._db.execute(
            'INSERT INTO said (at, command, subject, reason) VALUES (?, ?, ?, ?)',
            (_moment(at), command, subject, reason),
        )

    def _add(self, instruction_id: str, at: datetime, kind: Kind, note: str) -> Event:
        self._db.execute(
            'INSERT INTO event (instruction_id, at, kind, note) VALUES (?, ?, ?, ?)',
            (instruction_id, _moment(at), kind, note),
        )
        return Event(instruction_id, at, kind, note)

    def offer(self, instruction: Instruction, raw: bytes, at: datetime) -> Offer:
        """Record an instruction the first time, and compare its content afterwards.

        Changed content is never taken over. That it was seen is recorded, once
        for each new content.
        """
        key, digest = instruction.instruction_id, hashlib.sha256(raw).hexdigest()
        with self._transaction():
            self._see(at)
            row = self._db.execute(
                'SELECT sha256 FROM instruction WHERE instruction_id = ?', (key,)
            ).fetchone()
            if row is None:
                self._db.execute(
                    'INSERT INTO instruction VALUES (?, ?, ?, ?)',
                    (key, _moment(at), digest, raw.decode('utf-8')),
                )
                return Offer.NEW
            if row == (digest,):
                return Offer.KNOWN
            events = self.events(key)
            if not any(e.kind is Kind.CHANGED and e.note == digest for e in events):
                self._add(key, at, Kind.CHANGED, digest)
            return Offer.CHANGED

    def refuse(self, name: str, raw: bytes, reason: str, at: datetime) -> bool:
        """Record a file that is not an instruction; tell whether it is new."""
        digest = hashlib.sha256(raw).hexdigest()
        with self._transaction():
            self._see(at)
            if self._db.execute(
                'SELECT 1 FROM refusal WHERE name = ? AND sha256 = ?', (name, digest)
            ).fetchone():
                return False
            self._db.execute(
                'INSERT INTO refusal VALUES (?, ?, ?, ?)',
                (name, digest, _moment(at), reason),
            )
        return True

    def _undecided(self, instruction_id: str) -> bool:
        return not self._db.execute(
            f'SELECT 1 FROM event WHERE instruction_id = ? AND kind IN ({_OPENING})',  # noqa: S608 - a constant
            (instruction_id,),
        ).fetchone()

    def _select(self, condition: str) -> list[Instruction]:
        rows = self._db.execute(
            'SELECT content FROM instruction AS i '  # noqa: S608 - constants of this class
            f'WHERE {condition} ORDER BY instruction_id'
        )
        return [read_instruction(content.encode()) for (content,) in rows]

    def undecided(self) -> list[Instruction]:
        """Return the instructions without an opening event, the most urgent first."""
        found = self._select(
            'NOT EXISTS (SELECT 1 FROM event AS e WHERE '  # noqa: S608 - a constant
            f'e.instruction_id = i.instruction_id AND e.kind IN ({_OPENING}))'
        )
        return sorted(found, key=lambda item: item.opening.send_by)

    def unfinished(self) -> list[Instruction]:
        """Return the claimed instructions that are not finished, or came back after it."""
        return self._select(
            'EXISTS (SELECT 1 FROM event AS e WHERE '
            "e.instruction_id = i.instruction_id AND e.kind = 'claimed') "
            'AND COALESCE((SELECT e.kind FROM event AS e WHERE '
            "e.instruction_id = i.instruction_id AND e.kind IN ('finished', 'left') "
            "ORDER BY e.event_id DESC LIMIT 1), '') <> 'finished'"
        )

    def decided(self) -> list[Instruction]:
        """Return the instructions that have their opening event, by id."""
        return self._select(
            'EXISTS (SELECT 1 FROM event AS e WHERE '  # noqa: S608 - a constant
            f'e.instruction_id = i.instruction_id AND e.kind IN ({_OPENING}))'
        )

    def decide_opening(
        self,
        instruction: Instruction,
        limits: Limits,
        now: datetime,
        *,
        offered: bool,
        order: NewOrder | None = None,
        objection: str = '',
        checked: str = '',
        claim: str = '',
    ) -> Event | None:
        """Decide on the opening order at `now`, once and for good.

        Return the event that was recorded, or None while there is nothing to
        decide: the time has not come, the instruction already has its
        opening event, its file is not there as recorded (`offered` is
        False), or a person stopped the openings. The clock and the limits are
        checked and the claim written in one transaction, together with the
        order. Only the caller that gets `claimed` may send that order.
        `objection` is a reason to skip that the ledger does not know; `checked`
        and `claim` are kept with the decision.
        """
        key = instruction.instruction_id
        send_by = instruction.opening.send_by
        with self._transaction():
            self._see(now)
            if not self._undecided(key):
                return None
            if now >= send_by:
                return self._add(key, now, Kind.EXPIRED, '')
            if (
                now < instruction.not_before
                or not offered
                or self.switch() is not Switch.OFF
            ):
                return None
            if checked:
                self._add(key, now, Kind.CHECKED, checked)
            reason = objection or opening_refusal(
                instruction, limits, self.unfinished()
            )
            if reason:
                return self._add(key, now, Kind.SKIPPED, reason)
            if order is not None:
                self._add_order(key, order, now)
            return self._add(key, now, Kind.CLAIMED, claim)

    def _add_order(self, instruction_id: str, order: NewOrder, at: datetime) -> None:
        self._db.execute(
            'INSERT INTO sent VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                order.order_ref,
                instruction_id,
                order.role,
                order.side,
                order.shares,
                order.timing,
                order.contract_id,
                order.client_id,
                order.order_id,
                _moment(at),
            ),
        )

    def add_closing(
        self, instruction_id: str, order: NewOrder, now: datetime, refusal: Refusal
    ) -> str:
        """Write a closing order down, or say why it must not leave at `now`.

        `refusal` is asked in the same transaction, with the clock checked. An
        order that a person asks for leaves the instruction to them.
        """
        with self._transaction():
            self._see(now)
            if reason := refusal(now):
                return reason
            self._add_order(instruction_id, order, now)
            if order.role is Role.PERSON:
                self._leave(instruction_id, Why.BY_PERSON, now)
        return ''

    def reasons(self, instruction_id: str) -> list[Why]:
        """Say why an instruction is left to a person; nothing if it is not."""
        found: dict[Why, None] = {}
        for event in self.events(instruction_id):
            if event.kind is Kind.LEFT:
                found[Why(event.note)] = None
            elif event.kind is Kind.FINISHED:
                found.clear()
        return list(found)

    def leave(self, instruction_id: str, why: Why, at: datetime) -> None:
        """Leave an instruction to a person. Only `finish` ends that."""
        with self._transaction():
            self._leave(instruction_id, why, at)

    def _leave(self, instruction_id: str, why: Why, at: datetime) -> None:
        if why not in self.reasons(instruction_id):
            self._add(instruction_id, at, Kind.LEFT, why)

    def name(self, order_ref: str, perm_id: int) -> None:
        """Keep the permanent id IB gave an order."""
        with self._transaction():
            self._db.execute(
                'INSERT INTO permanent VALUES (?, ?)', (order_ref, perm_id)
            )

    def learn(
        self,
        order: OrderRecord,
        kind: Step,
        at: datetime,
        *,
        shares: int | None = None,
        note: str = '',
    ) -> bool:
        """Record what was learned of an order; tell whether it says anything new."""
        ref = order.order.order_ref
        with self._transaction():
            steps = self._steps(ref)
            if kind in STATES:
                last = [
                    (s.kind, s.note)
                    for s in steps
                    if s.kind in STATES or s.kind is Step.ENDED
                ]
                known = last[-1:] == [(kind, note)]
            elif kind is Step.COUNTED:
                known = any(s.kind is kind and s.shares == shares for s in steps)
            else:
                known = kind is not Step.CANCEL and any(
                    (s.kind, s.shares, s.note) == (kind, shares, note) for s in steps
                )
            if not known:
                self._db.execute(
                    'INSERT INTO step (order_ref, at, kind, shares, note) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (ref, _moment(at), kind, shares, note),
                )
        return not known

    def _steps(self, order_ref: str) -> tuple[StepRecord, ...]:
        rows = self._db.execute(
            'SELECT at, kind, shares, note FROM step WHERE order_ref = ? '
            'ORDER BY step_id',
            (order_ref,),
        )
        return tuple(
            StepRecord(datetime.fromisoformat(at), Step(kind), shares, note)
            for at, kind, shares, note in rows
        )

    def add_fill(self, fill: Fill, commission: Commission | None) -> bool:
        """Record an execution and its commission, each once; tell whether it is new.

        An execution reported again with other contents is refused, and so is
        one that cannot be a revision of those before it. A fill that got in
        and contradicts another would stop every later reading of the order.
        """
        key = fill.execution_id
        row = (fill.client_order_id, fill.quantity, fill.price, _moment(fill.at))
        with self._transaction():
            known = self._db.execute(
                'SELECT order_ref, shares, price, at FROM fill WHERE execution_id = ?',
                (key,),
            ).fetchone()
            if known is None:
                merge_fills(
                    [*self._fills(fill.client_order_id, fill.contract_id), fill]
                )
                self._db.execute(
                    'INSERT INTO fill VALUES (?, ?, ?, ?, ?)',
                    (key, *row[:2], str(row[2]), row[3]),
                )
            elif (*known[:2], Decimal(known[2]), known[3]) != row:
                message = f'an execution of {fill.client_order_id} was reported twice, differently'
                raise InstructionLedgerError(message)
            if commission is not None and key not in self._commissions(
                fill.client_order_id
            ):
                self._db.execute(
                    'INSERT INTO commission VALUES (?, ?, ?)',
                    (key, str(commission.amount), commission.currency),
                )
        return known is None

    def _fills(self, order_ref: str, contract_id: int) -> list[Fill]:
        """Return every revision of an order's executions."""
        rows = self._db.execute(
            'SELECT execution_id, shares, price, at FROM fill WHERE order_ref = ?',
            (order_ref,),
        )
        return [
            Fill(
                key,
                order_ref,
                contract_id,
                shares,
                Decimal(price),
                datetime.fromisoformat(at),
                'api',
            )
            for key, shares, price, at in rows
        ]

    def _commissions(self, order_ref: str) -> dict[str, Commission]:
        rows = self._db.execute(
            'SELECT execution_id, amount, currency FROM commission '
            'JOIN fill USING (execution_id) WHERE order_ref = ?',
            (order_ref,),
        )
        return {key: Commission(Decimal(amount), cur) for key, amount, cur in rows}

    def commissions(self, order: OrderRecord) -> list[Commission | None]:
        """Return the commission of each of an order's fills, or None while unknown."""
        known = self._commissions(order.order.order_ref)
        return [known.get(fill.execution_id) for fill in order.fills]

    def orders(self, instruction_id: str | None = None) -> list[OrderRecord]:
        """Return the orders of one instruction, or of all, oldest first."""
        if self._orders is None:
            self._orders = self._read_orders()
        return [
            order
            for order in self._orders
            if instruction_id in {None, order.instruction_id}
        ]

    def _read_orders(self) -> list[OrderRecord]:
        rows = self._db.execute(
            'SELECT s.order_ref, instruction_id, role, side, shares, timing, '
            'contract_id, client_id, order_id, at, COALESCE(perm_id, 0) '
            'FROM sent AS s LEFT JOIN permanent AS p ON p.order_ref = s.order_ref '
            'ORDER BY at, s.order_ref'
        ).fetchall()
        return [
            OrderRecord(
                NewOrder(
                    ref,
                    Role(role),
                    Side(side),
                    shares,
                    Timing(timing),
                    contract,
                    client,
                    number,
                ),
                key,
                datetime.fromisoformat(at),
                perm_id,
                self._steps(ref),
                tuple(merge_fills(self._fills(ref, contract))),
            )
            for (
                ref,
                key,
                role,
                side,
                shares,
                timing,
                contract,
                client,
                number,
                at,
                perm_id,
            ) in rows
        ]

    def add_event(
        self, instruction_id: str, kind: Kind, note: str, at: datetime
    ) -> None:
        """Record something else about an instruction."""
        with self._transaction():
            self._add(instruction_id, at, kind, note)

    def finish(self, instruction_id: str, note: str, at: datetime) -> Event:
        """Record that nothing of a claimed instruction is left."""
        with self._transaction():
            kinds = [event.kind for event in self.events(instruction_id)]
            if Kind.CLAIMED not in kinds:
                message = 'that instruction was not claimed'
                raise InstructionLedgerError(message)
            return self._add(instruction_id, at, Kind.FINISHED, note)

    def events(self, instruction_id: str) -> list[Event]:
        """Return an instruction's events, oldest first."""
        rows = self._db.execute(
            'SELECT instruction_id, at, kind, note FROM event '
            'WHERE instruction_id = ? ORDER BY event_id',
            (instruction_id,),
        )
        return [
            Event(key, datetime.fromisoformat(at), Kind(kind), note)
            for key, at, kind, note in rows
        ]
