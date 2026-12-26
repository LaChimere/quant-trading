"""The ledger of the `instructions` command: a SQLite file of its own (design section 4.11).

It holds every instruction as it was first read, the events of each, and the
files that were refused. Rows are only ever added; the file itself refuses to
change, remove or replace one, whichever program asks. An instruction gets one
opening event, `claimed`, `skipped` or `expired`, and the file refuses a second
one. `claimed` is written before anything is sent, so a crash can lose an
opening order but not repeat it. Every other order is written before it is sent
as well. The one row that changes is the latest moment the ledger has seen, which
only moves forward; a person can start a new count with a reason, and the former
one stays.
"""

import hashlib
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self
lazy from collections.abc import Generator

from quant_trading.common.records import Fill
from quant_trading.instruction_broker.port import Timing
from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits, opening_refusal
from quant_trading.orders.fills import merge_fills
from quant_trading.orders.planning import Side
from quant_trading.run.report import eastern

SCHEMA_VERSION = 2
_BUSY_SECONDS = 5.0


class Purpose(StrEnum):
    """What a ledger file is for. One file never serves both."""

    DRY_RUN = 'dry run'
    SEND = 'send'


class Kind(StrEnum):
    """What an event says of its instruction."""

    CHANGED = 'changed'
    """The file was found with other content; the recorded one stands."""
    CHECKED = 'checked'
    """What was known of borrowing the shares when the opening was decided."""
    CLAIMED = 'claimed'
    """The one opening order is due and within the limits."""
    SKIPPED = 'skipped'
    """The opening order is not sent, for the reason in the note."""
    EXPIRED = 'expired'
    """The opening order's time passed before it was sent."""
    AGREED = 'agreed'
    """From here on IB's position is the one the recorded fills leave."""
    DIFFERED = 'differed'
    """From here on it is another."""
    LATE = 'late'
    """The position was still there after its closing session."""
    PRICES = 'prices'
    """The daily open and close of a session it traded in."""
    SOUGHT = 'sought'
    """Commissions or prices that were missing were asked for."""
    FINISHED = 'finished'
    """Nothing of a claimed instruction is left to do."""
    REOPENED = 'reopened'
    """Something came to light after the end, so it is looked after again."""


class Role(StrEnum):
    """Which end of an instruction an order serves."""

    OPEN = 'open'
    CLOSE = 'close'


class Step(StrEnum):
    """What was learned of one order."""

    TRIED = 'tried'
    """Every check has passed and the order is handed to the connection."""
    NOT_SENT = 'not sent'
    """It is certain that it did not leave."""
    ANSWERED = 'answered'
    """The first answer, as the note says. It does not prove a working order."""
    LISTED = 'listed'
    """IB's list shows it as it was sent, free to trade."""
    HELD = 'held'
    """IB keeps it back, as while it looks for shares to borrow."""
    ODD = 'odd'
    """IB lists it in a state, or as an order, that protects nothing."""
    MISSING = 'missing'
    """IB shows it nowhere. That proves nothing: it may still trade."""
    REJECTED = 'rejected'
    CANCEL = 'cancel'
    """A cancel was requested, which is not yet a cancelled order."""
    COUNTED = 'counted'
    """IB's own record of the order says that so many shares are filled."""
    ENDED = 'ended'
    """IB says that it trades no more; with the final count, if IB gave one."""
    SETTLED = 'settled'
    """A person looked it up: it trades no more and filled so many shares."""


class Switch(StrEnum):
    """What a person told the command to do until further notice."""

    OFF = 'off'
    HALT = 'halt'
    """Open nothing, cancel openings, keep closing orders."""
    FLATTEN = 'flatten'
    """Open nothing, cancel everything and close at the market."""


def _listed(values: type[StrEnum]) -> str:
    """Return the SQL list of an enumeration's values."""
    return ', '.join(f"'{value}'" for value in values)


_OPENING = "'claimed', 'skipped', 'expired'"
_EVENT_TAKEN = (
    'event_id = NEW.event_id OR (instruction_id = NEW.instruction_id AND '  # noqa: S608 - constants
    f'(kind IN ({_OPENING}) AND NEW.kind IN ({_OPENING}) '
    "OR kind = 'finished' AND NEW.kind = 'finished' AND NOT EXISTS ("
    'SELECT 1 FROM event AS later WHERE later.event_id > event.event_id '
    "AND later.instruction_id = event.instruction_id AND later.kind = 'reopened')))"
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
    text TEXT NOT NULL,
    for_person INTEGER NOT NULL CHECK (for_person IN (0, 1)),
    open INTEGER NOT NULL CHECK (open IN (0, 1))
) STRICT""",
    """CREATE TABLE alarm (
    alarm_id INTEGER PRIMARY KEY CHECK (alarm_id > 0),
    at TEXT NOT NULL,
    text TEXT NOT NULL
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
    at TEXT NOT NULL
) STRICT, WITHOUT ROWID""",
    """CREATE UNIQUE INDEX one_opening_order ON sent (instruction_id)
    WHERE role = 'open'""",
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
    'alarm': 'alarm_id = NEW.alarm_id',
    'instruction': 'instruction_id = NEW.instruction_id',
    'event': _EVENT_TAKEN,
    'sent': (
        'order_ref = NEW.order_ref OR (instruction_id = NEW.instruction_id '
        "AND role = 'open' AND NEW.role = 'open')"
    ),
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


@dataclass(frozen=True, slots=True)
class Event:
    """One recorded event."""

    instruction_id: str
    at: datetime
    kind: Kind
    note: str


@dataclass(frozen=True, slots=True)
class NewOrder:
    """An order to write down before it is sent."""

    order_ref: str
    role: Role
    side: Side
    shares: int
    timing: Timing
    contract_id: int


@dataclass(frozen=True, slots=True)
class StepRecord:
    """One thing learned of an order."""

    at: datetime
    kind: Step
    shares: int | None
    note: str


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """An order with everything the ledger holds of it."""

    order: NewOrder
    instruction_id: str
    at: datetime
    """When it was written down, just before it was sent."""
    steps: tuple[StepRecord, ...]
    fills: tuple[Fill, ...]
    """Each execution once, in its latest revision."""

    @property
    def filled(self) -> int:
        """Return the shares filled, by the executions or by IB's count if that is more."""
        counted = [step.shares or 0 for step in self.steps]
        return max(sum(fill.quantity for fill in self.fills), *counted, 0)

    @property
    def _end(self) -> StepRecord | None:
        """Return the latest proof that it trades no more, unless it was seen again."""
        for step in reversed(self.steps):
            if step.kind in _ENDS:
                return step
            if step.kind in _ALIVE:
                return None
        return None

    @property
    def over(self) -> bool:
        """Tell whether it is proven that the order trades no more."""
        return self._end is not None or self.filled >= self.order.shares

    @property
    def over_since(self) -> datetime | None:
        """Return when the proof was found."""
        end = self._end
        return None if end is None else end.at

    @property
    def final(self) -> bool:
        """Tell whether it is proven as well how many shares it filled."""
        end = self._end
        return self.filled >= self.order.shares or (
            end is not None and end.shares is not None
        )

    @property
    def remaining(self) -> int:
        """Return the shares it can still trade, for all that is known."""
        return 0 if self.over else self.order.shares - self.filled

    @property
    def state(self) -> Step | None:
        """Return the last thing learned of whether it is working."""
        return next(
            (s.kind for s in reversed(self.steps) if s.kind in _ENDS | _ALIVE | _DOUBT),
            None,
        )

    def first(self, *kinds: Step) -> datetime | None:
        """Return when one of these was first learned."""
        return next((step.at for step in self.steps if step.kind in kinds), None)


_ENDS = frozenset({Step.NOT_SENT, Step.REJECTED, Step.ENDED, Step.SETTLED})
_ALIVE = frozenset({Step.LISTED, Step.HELD, Step.ODD})
_DOUBT = frozenset({Step.ANSWERED, Step.MISSING})


@dataclass(frozen=True, slots=True)
class Issue:
    """Something that is wrong until a later pass, or a person, finds it in order."""

    since: datetime
    text: str
    for_person: bool
    """Only a person can say that it is over."""


@dataclass(frozen=True, slots=True)
class Commission:
    """What IB charged for one execution."""

    amount: Decimal
    currency: str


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
        self, key: str, text: str, at: datetime, *, for_person: bool = False
    ) -> None:
        """Keep something wrong until it is cleared. Raising it again changes nothing."""
        with self._transaction():
            known = self._issues().get(key)
            if known is None or known.text != text:
                self._add_issue(key, text, at, for_person=for_person, is_open=True)

    def clear_issue(self, key: str, at: datetime) -> None:
        """Record that it was found in order."""
        with self._transaction():
            known = self._issues().get(key)
            if known is not None:
                self._add_issue(
                    key, known.text, at, for_person=known.for_person, is_open=False
                )

    def _add_issue(
        self, key: str, text: str, at: datetime, *, for_person: bool, is_open: bool
    ) -> None:
        self._db.execute(
            'INSERT INTO issue (at, key, text, for_person, open) '
            'VALUES (?, ?, ?, ?, ?)',
            (_moment(at), key, text, int(for_person), int(is_open)),
        )

    def _issues(self) -> dict[str, Issue]:
        found: dict[str, Issue] = {}
        rows = self._db.execute(
            'SELECT key, at, text, for_person, open FROM issue ORDER BY issue_id'
        )
        for key, at, text, for_person, is_open in rows:
            before = found.pop(key, None)
            if is_open:
                since = before.since if before else datetime.fromisoformat(at)
                found[key] = Issue(since, text, bool(for_person))
        return found

    def issues(self) -> dict[str, Issue]:
        """Return what is wrong at present, by key."""
        return self._issues()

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

    def record_alarm(self, text: str, at: datetime, *, quiet: timedelta) -> None:
        """Keep an alarm, unless the same one was kept within `quiet` before."""
        with self._transaction():
            if self._db.execute(
                'SELECT 1 FROM alarm WHERE text = ? AND at > ? AND at <= ?',
                (text, _moment(at - quiet), _moment(at)),
            ).fetchone():
                return
            self._db.execute(
                'INSERT INTO alarm (at, text) VALUES (?, ?)', (_moment(at), text)
            )

    def alarms(self, since: datetime) -> list[tuple[datetime, str]]:
        """Return the alarms kept since a moment, oldest first."""
        rows = self._db.execute(
            'SELECT at, text FROM alarm WHERE at >= ? ORDER BY alarm_id',
            (_moment(since),),
        )
        return [(datetime.fromisoformat(at), text) for at, text in rows]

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
        """Return the claimed instructions that are not finished, or were reopened."""
        return self._select(
            'EXISTS (SELECT 1 FROM event AS e WHERE '
            "e.instruction_id = i.instruction_id AND e.kind = 'claimed') "
            'AND COALESCE((SELECT e.kind FROM event AS e WHERE '
            "e.instruction_id = i.instruction_id AND e.kind IN ('finished', 'reopened') "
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
        lead: timedelta = timedelta(0),
    ) -> Event | None:
        """Decide on the opening order at `now`, once and for good.

        Return the event that was recorded, or None while there is nothing to
        decide: the time has not come, the instruction already has its
        opening event, its file is not there as recorded (`offered` is
        False), a person stopped the openings, or less than `lead` is left to
        send it. The clock and the limits are checked and the claim written in
        one transaction, together with the order. Only the caller that gets
        `claimed` may send that order. `objection` is a reason to skip that
        the ledger does not know; `checked` and `claim` are kept with the decision.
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
                or now >= send_by - lead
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
            'INSERT INTO sent VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (
                order.order_ref,
                instruction_id,
                order.role,
                order.side,
                order.shares,
                order.timing,
                order.contract_id,
                _moment(at),
            ),
        )

    def add_closing(self, instruction_id: str, order: NewOrder, at: datetime) -> None:
        """Write a closing order down before it is sent."""
        with self._transaction():
            self._add_order(instruction_id, order, at)

    def add_step(
        self,
        order_ref: str,
        kind: Step,
        at: datetime,
        *,
        shares: int | None = None,
        note: str = '',
    ) -> None:
        """Record what was learned of an order."""
        with self._transaction():
            self._db.execute(
                'INSERT INTO step (order_ref, at, kind, shares, note) '
                'VALUES (?, ?, ?, ?, ?)',
                (order_ref, _moment(at), kind, shares, note),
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

    def order_refs(self) -> dict[str, str]:
        """Return the instruction of every order ever written down."""
        return dict(self._db.execute('SELECT order_ref, instruction_id FROM sent'))

    def orders(self, instruction_id: str) -> list[OrderRecord]:
        """Return an instruction's orders, oldest first."""
        rows = self._db.execute(
            'SELECT order_ref, role, side, shares, timing, contract_id, at FROM sent '
            'WHERE instruction_id = ? ORDER BY at, role DESC, order_ref',
            (instruction_id,),
        ).fetchall()
        result: list[OrderRecord] = []
        for ref, role, side, shares, timing, contract, at in rows:
            steps = self._db.execute(
                'SELECT at, kind, shares, note FROM step WHERE order_ref = ? '
                'ORDER BY step_id',
                (ref,),
            )
            result.append(
                OrderRecord(
                    NewOrder(
                        ref, Role(role), Side(side), shares, Timing(timing), contract
                    ),
                    instruction_id,
                    datetime.fromisoformat(at),
                    tuple(
                        StepRecord(datetime.fromisoformat(when), Step(kind), n, note)
                        for when, kind, n, note in steps
                    ),
                    tuple(merge_fills(self._fills(ref, contract))),
                )
            )
        return result

    def add_event(
        self, instruction_id: str, kind: Kind, note: str, at: datetime
    ) -> None:
        """Record something else about an instruction."""
        with self._transaction():
            self._add(instruction_id, at, kind, note)

    def check_opening(self, instruction: Instruction, now: datetime) -> str:
        """Say why a claimed opening order must not leave at `now`, after all.

        This is the last look before it does. The clock is recorded with it.
        """
        with self._transaction():
            self._see(now)
        if self.switch() is not Switch.OFF:
            return 'a person stopped the openings'
        if now >= instruction.opening.send_by:
            return 'its time has passed'
        return ''

    def settle(self, order_ref: str, shares: int, reason: str, at: datetime) -> None:
        """Record what a person found out about an order: over, with so many shares."""
        key = self.order_refs().get(order_ref)
        if key is None:
            message = 'the ledger has no such order'
            raise InstructionLedgerError(message)
        order = next(o for o in self.orders(key) if o.order.order_ref == order_ref)
        if order.final:
            message = 'that order is settled already'
            raise InstructionLedgerError(message)
        if not order.filled <= shares <= order.order.shares:
            message = (
                f'the order filled at least {order.filled} and at most '
                f'{order.order.shares} shares'
            )
            raise InstructionLedgerError(message)
        self.add_step(order_ref, Step.SETTLED, at, shares=shares, note=reason)

    def finish(self, instruction_id: str, note: str, at: datetime) -> Event:
        """Record that nothing of a claimed instruction is left to do."""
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
