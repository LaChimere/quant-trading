"""The ledger of the `instructions` command: a SQLite file of its own (design section 4.11).

It holds every instruction as it was first read, the events of each, and the
files that were refused. Rows are only ever added; the file itself refuses a
change or a removal. An instruction gets one opening event, `claimed`,
`skipped` or `expired`, and the file refuses a second one. `claimed` is written
before anything is sent, so a crash can lose an opening order but not repeat it.
"""

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Self
lazy from collections.abc import Generator
lazy from pathlib import Path

from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits, opening_refusal

SCHEMA_VERSION = 1
_BUSY_SECONDS = 5.0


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


_OPENING = "'claimed', 'skipped', 'expired'"
_TABLES = ('ledger', 'instruction', 'event', 'refusal')
_SCHEMA = (
    'CREATE TABLE ledger (account TEXT NOT NULL) STRICT',
    """CREATE TABLE instruction (
    instruction_id TEXT PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    content TEXT NOT NULL
) STRICT""",
    f"""CREATE TABLE event (
    event_id INTEGER PRIMARY KEY,
    instruction_id TEXT NOT NULL REFERENCES instruction,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ({', '.join(f"'{kind}'" for kind in Kind)})),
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
) STRICT""",
    *(
        f"""CREATE TRIGGER {table}_{action} BEFORE {action} ON {table}
    BEGIN SELECT RAISE(ABORT, 'rows are only added'); END"""
        for table in _TABLES
        for action in ('UPDATE', 'DELETE')
    ),
)


class InstructionLedgerError(ValueError):
    """The file is not this command's ledger, or refuses what was asked of it."""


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


class InstructionLedger:
    """One open ledger file of one account."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Wrap a connection that `open` has prepared."""
        self._db = connection

    @classmethod
    def open(cls, path: Path, account: str) -> Self:
        """Open the ledger, creating it when the file is missing or empty.

        A file with other tables or of another account is refused and not
        changed. The messages hold neither the path nor the account id.
        """
        connection = sqlite3.connect(path, isolation_level=None, timeout=_BUSY_SECONDS)
        ledger = cls(connection)
        try:
            connection.execute('PRAGMA foreign_keys = ON')
            connection.execute('PRAGMA synchronous = FULL')
            with ledger._transaction():
                ledger._prepare(account)
        except BaseException:
            connection.close()
            raise
        return ledger

    def _prepare(self, account: str) -> None:
        """Write the tables into an empty file, and check those of any other."""
        found = self._db.execute(
            'SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid'
        ).fetchall()
        (version,) = self._db.execute('PRAGMA user_version').fetchone()
        if not found and version == 0:
            for statement in _SCHEMA:
                self._db.execute(statement)
            self._db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            self._db.execute('INSERT INTO ledger VALUES (?)', (account,))
        elif version != SCHEMA_VERSION or [sql for (sql,) in found] != list(_SCHEMA):
            message = 'the file is not a ledger of instructions of this version'
            raise InstructionLedgerError(message)
        elif self._db.execute('SELECT account FROM ledger').fetchall() != [(account,)]:
            message = 'the ledger belongs to another account'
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
            added = self._db.execute(
                'INSERT OR IGNORE INTO refusal VALUES (?, ?, ?, ?)',
                (name, digest, _moment(at), reason),
            )
        return added.rowcount == 1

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
        False). The limits are checked and the claim written in one transaction. Only the
        caller that gets `claimed` may send the order.
        """
        key = instruction.instruction_id
        with self._transaction():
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
