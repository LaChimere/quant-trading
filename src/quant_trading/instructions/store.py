"""The ledger of the `instructions` command: a SQLite file of its own (design section 4.11).

It holds every instruction as it was first read, the events of each, and the
files that were refused. Rows are only ever added; the file itself refuses to
change, remove or replace one, whichever program asks. An instruction gets one
opening event, `claimed`, `skipped` or `expired`, and the file refuses a second
one. `claimed` is written before anything is sent, so a crash can lose an
opening order but not repeat it. The one row that changes is the latest moment
the ledger has seen, which only moves forward.
"""

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self
lazy from collections.abc import Generator

from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits, opening_refusal
from quant_trading.run.report import eastern

SCHEMA_VERSION = 1
_BUSY_SECONDS = 5.0


class Purpose(StrEnum):
    """What a ledger file is for. One file never serves both."""

    DRY_RUN = 'dry run'
    SEND = 'send'


class Kind(StrEnum):
    """What an event says of its instruction."""

    CHANGED = 'changed'
    """The file was found with other content; the recorded one stands."""
    CLAIMED = 'claimed'
    """The one opening order is due and within the limits."""
    SKIPPED = 'skipped'
    """The opening order is not sent, for the reason in the note."""
    EXPIRED = 'expired'
    """The opening order's time passed before it was sent."""
    FINISHED = 'finished'
    """Nothing of a claimed instruction is left to do."""


def _listed(values: type[StrEnum]) -> str:
    """Return the SQL list of an enumeration's values."""
    return ', '.join(f"'{value}'" for value in values)


_OPENING = "'claimed', 'skipped', 'expired'"
_EVENT_TAKEN = (
    'event_id = NEW.event_id OR (instruction_id = NEW.instruction_id AND '
    f'(kind IN ({_OPENING}) AND NEW.kind IN ({_OPENING}) '
    "OR kind = 'finished' AND NEW.kind = 'finished'))"
)
_SCHEMA = (
    f"""CREATE TABLE ledger (
    account TEXT PRIMARY KEY,
    purpose TEXT NOT NULL CHECK (purpose IN ({_listed(Purpose)}))
) STRICT, WITHOUT ROWID""",
    """CREATE TABLE clock (
    only INTEGER PRIMARY KEY CHECK (only = 1),
    latest TEXT NOT NULL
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
    """CREATE UNIQUE INDEX one_end ON event (instruction_id)
    WHERE kind = 'finished'""",
    """CREATE TABLE refusal (
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (name, sha256)
) STRICT, WITHOUT ROWID""",
    *(
        f"""CREATE TRIGGER {table}_{action} BEFORE {action} ON {table}
    BEGIN SELECT RAISE(ABORT, 'rows are only added'); END"""
        for table in ('ledger', 'instruction', 'event', 'refusal')
        for action in ('UPDATE', 'DELETE')
    ),
    """CREATE TRIGGER clock_DELETE BEFORE DELETE ON clock
    BEGIN SELECT RAISE(ABORT, 'the clock only moves forward'); END""",
    """CREATE TRIGGER clock_UPDATE BEFORE UPDATE ON clock
    WHEN NEW.latest < OLD.latest
    BEGIN SELECT RAISE(ABORT, 'the clock only moves forward'); END""",
    # INSERT OR REPLACE removes the row in its way without a DELETE trigger, so
    # each table looks for such a row before the insert.
    *(
        f"""CREATE TRIGGER {table}_INSERT BEFORE INSERT ON {table}
    WHEN EXISTS (SELECT 1 FROM {table} WHERE {taken})
    BEGIN SELECT RAISE(ABORT, 'the row exists'); END"""  # noqa: S608 - constants
        for table, taken in (
            ('ledger', 'true'),
            ('clock', 'true'),
            ('instruction', 'instruction_id = NEW.instruction_id'),
            ('event', _EVENT_TAKEN),
            ('refusal', 'name = NEW.name AND sha256 = NEW.sha256'),
        )
    ),
)


class InstructionLedgerError(ValueError):
    """The file is not this command's ledger, or refuses what was asked of it."""


class ClockWentBackError(InstructionLedgerError):
    """The clock is behind a moment the ledger has seen; nothing was recorded."""


class Offer(StrEnum):
    """What a file's content is to the ledger."""

    NEW = 'new'
    KNOWN = 'known'
    CHANGED = 'changed'


@dataclass(frozen=True, slots=True)
class Event:
    """One recorded event."""

    instruction_id: str
    at: datetime
    kind: Kind
    note: str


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

    @classmethod
    def open(cls, path: Path, account: str, purpose: Purpose) -> Self:
        """Open the ledger, creating it when there is no file.

        An empty file is refused: this class never leaves one, so it was a
        ledger. A file with other tables, of another account or for another
        purpose is refused too. None of them is changed. The messages hold
        neither the path nor the account id.
        """
        if not path.exists():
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
        and the clean-up touch no file of anybody else. A crash can leave the
        folder behind, and never a file at `path`. A file that has appeared
        there in the meantime is not replaced: the link then fails.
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

    def _see(self, now: datetime) -> None:
        """Keep the latest moment seen; the caller holds the transaction."""
        moment = _moment(now)
        row = self._db.execute('SELECT latest FROM clock').fetchone()
        if row is None:
            self._db.execute('INSERT INTO clock VALUES (1, ?)', (moment,))
        elif moment < row[0]:
            latest = eastern(datetime.fromisoformat(row[0]))
            message = (
                f'the clock says {eastern(now)}, which is before {latest}, a moment '
                'this ledger has seen; no opening order is decided until the clock '
                'has caught up'
            )
            raise ClockWentBackError(message)
        else:
            self._db.execute('UPDATE clock SET latest = ?', (moment,))

    def observe(self, now: datetime) -> None:
        """Record a reading of the clock, or raise `ClockWentBackError`.

        The ledger remembers the latest reading for every later process. An
        opening order whose time had passed at one reading is then never in
        time at another. A clock that only went back unnoticed, between two
        readings, cannot be told.
        """
        with self._transaction():
            self._see(now)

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
        """Return the claimed instructions that are not finished."""
        return self._select(
            'EXISTS (SELECT 1 FROM event AS e WHERE '
            "e.instruction_id = i.instruction_id AND e.kind = 'claimed') "
            'AND NOT EXISTS (SELECT 1 FROM event AS e WHERE '
            "e.instruction_id = i.instruction_id AND e.kind = 'finished')"
        )

    def decide_opening(
        self, instruction: Instruction, limits: Limits, now: datetime, *, offered: bool
    ) -> Event | None:
        """Decide on the opening order at `now`, once and for good.

        Return the event that was recorded, or None while there is nothing to
        decide: the time has not come, the instruction already has its
        opening event, or its file is not there as recorded (`offered` is
        False). The clock and the limits are checked and the claim written in
        one transaction. Only the caller that gets `claimed` may send the order.
        """
        key = instruction.instruction_id
        with self._transaction():
            self._see(now)
            if not self._undecided(key):
                return None
            if now >= instruction.opening.send_by:
                return self._add(key, now, Kind.EXPIRED, '')
            if now < instruction.not_before or not offered:
                return None
            if reason := opening_refusal(instruction, limits, self.unfinished()):
                return self._add(key, now, Kind.SKIPPED, reason)
            return self._add(key, now, Kind.CLAIMED, '')

    def finish(self, instruction_id: str, note: str, at: datetime) -> Event:
        """Record that nothing of a claimed instruction is left to do."""
        with self._transaction():
            self._see(at)
            if not any(e.kind is Kind.CLAIMED for e in self.events(instruction_id)):
                message = f'{instruction_id} was not claimed'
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
