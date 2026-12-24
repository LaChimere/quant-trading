"""When a timer may start `settle` and `run` without the owner (design section 4.7).

A timer such as launchd starts one tick every few minutes. A tick asks the
exchange calendar, in UTC, whether a job is due, and the attempts file of the
account whether it has started that job already, and starts at most one.
The owner travels, so no time here is local: launchd's own calendar would
fire at the machine's local time, and is not used.
"""

import contextlib
import json
import os
import plistlib
import re
import tempfile
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import cast
lazy from collections.abc import Sequence

from quant_trading.run.schedule import rebalance_window
lazy from quant_trading.run.schedule import Frequency, RebalanceWindow, Session

SETTLE_AFTER_OPEN = timedelta(minutes=11)
"""`settle` reads the opening auction's fills this long after the open, on the fill day."""
RUN_AFTER_CLOSE = timedelta(minutes=12)
"""`run` starts this long after the evaluation day's close, once its bar is final."""
MAX_ATTEMPTS = 3
"""How often one job is started for one day before the tick gives it up."""
DIVIDEND_LEAD = timedelta(minutes=90)
RETRY_GAP = timedelta(minutes=30)
"""How long the tick waits after an attempt ended with a status other than 0."""
TICK_SECONDS = 300
"""How often launchd starts a tick."""
PREPARATION = timedelta(minutes=5)
"""What a job is given to finish in, when the owner is told until when to log in."""
LABEL_PREFIX = 'io.github.lachimere.quant-trading.'
_STEM = re.compile(r'[A-Za-z0-9-]{1,40}')
_SYSTEM_PATH = '/usr/bin:/bin:/usr/sbin:/sbin'


class Job(StrEnum):
    """What a tick can start; the values are the commands' names."""

    SETTLE = 'settle'
    RUN = 'run'


@dataclass(frozen=True, slots=True)
class Due:
    """A job that is due, and the day it is due for."""

    job: Job
    day: date
    """The session for `settle`; the evaluation day for `run`."""
    latest: datetime = field(compare=False)
    """It can start before this moment: a session's close, or a run's cutoff."""
    window: RebalanceWindow | None = field(default=None, compare=False)
    """A run uses this tick's calendar for both eligibility and reporting."""

    def login_by(self, send_margin: timedelta) -> datetime:
        """Return until when a login leaves a whole tick and time to finish.

        `latest` itself is of no use to the owner: the next tick may come five
        minutes after a login, and a run sends nothing in the last margin.
        """
        margin = send_margin if self.job is Job.RUN else timedelta(0)
        return self.latest - margin - timedelta(seconds=TICK_SECONDS) - PREPARATION


@dataclass(frozen=True, slots=True)
class PendingDividend:
    """The contracts whose evaluation-day event still needs a usable Yahoo answer."""

    fill: date
    contracts: frozenset[int]
    deferred: bool | None
    """None while the second attempt's outcome is unknown."""


@dataclass(frozen=True, slots=True)
class Attempts:
    """What the ticks have started of one job for one day."""

    day: date
    count: int
    last: datetime
    """When the last attempt started, or ended once it has."""
    done: bool
    """The last attempt ended with status 0."""
    pending: PendingDividend | None = None

    def start_record(self) -> Attempts:
        """Guard the last retry until the second result replaces this record."""
        if (
            self.count == MAX_ATTEMPTS - 1
            and self.pending
            and len(self.pending.contracts) == 1
        ):
            return replace(self, pending=replace(self.pending, deferred=None))
        return self

    def failed_dividend_check(
        self, window: RebalanceWindow, missing: frozenset[int]
    ) -> Attempts:
        """Defer only a repeat of the first failure. Keep every event to recheck."""
        deferred = (
            self.count == MAX_ATTEMPTS - 1
            and self.pending is not None
            and len(missing) == 1
            and self.pending.contracts == missing
        )
        if self.pending:
            missing |= self.pending.contracts
        pending = PendingDividend(window.fill.day, missing, deferred=deferred)
        return replace(self, pending=pending)

    def retry_at(self, window: RebalanceWindow) -> datetime:
        """Return the earliest next tick, including the gap from the end."""
        earliest = self.last.astimezone(UTC) + RETRY_GAP
        if self.pending and self.pending.deferred is not False:
            return max(earliest, window.fill.opens - DIVIDEND_LEAD)
        return earliest

    def allows(self, window: RebalanceWindow, now: datetime, margin: timedelta) -> bool:
        """Keep the retry in the original rebalance even after sleep or a calendar change."""
        if self.pending is None:
            return True
        if self.day != window.evaluation.day or self.pending.fill != window.fill.day:
            return False
        if self.pending.deferred is not False:
            return window.fill.opens - DIVIDEND_LEAD <= now < window.cutoff - margin
        return True


class AttemptsFileError(ValueError):
    """The attempts file cannot be read; the message says why."""


def due_job(
    now: datetime,
    sessions: Sequence[Session],
    *,
    frequency: Frequency,
    cutoff_lead: timedelta,
) -> Due | None:
    """Return the job that is due at `now`, or None.

    `settle` is due during a session, from `SETTLE_AFTER_OPEN` after its open
    to its close. `run` is due from `RUN_AFTER_CLOSE` after an evaluation
    day's close until its cutoff, which is before the next open; the two
    never overlap. `sessions` are what `rebalance_window` needs.
    """
    if now.utcoffset() is None:
        message = 'now must have a time zone'
        raise ValueError(message)
    for session in sessions:
        if session.opens + SETTLE_AFTER_OPEN <= now < session.closes:
            return Due(Job.SETTLE, session.day, session.closes)
    window = rebalance_window(
        now, sessions, frequency=frequency, cutoff_lead=cutoff_lead
    )
    if not window.cutoff_passed and now >= window.evaluation.closes + RUN_AFTER_CLOSE:
        return Due(Job.RUN, window.evaluation.day, window.cutoff, window)
    return None


def should_start(
    attempts: dict[Job, Attempts],
    due: Due,
    now: datetime,
    *,
    send_margin: timedelta = timedelta(0),
) -> bool:
    """Say whether a tick starts the job that is due.

    A job is started once a day, and again `RETRY_GAP` after a failure
    ended, up to `MAX_ATTEMPTS` times. A clock that went back starts
    nothing: one that is before any job's last attempt, or on an earlier
    day than any job's record. Days only move on: a run's evaluation day
    is before the next session's `settle`, which is before that session's
    run.
    """
    if any(entry.day > due.day or entry.last > now for entry in attempts.values()):
        return False
    previous = attempts.get(due.job)
    if previous is None or previous.day < due.day:
        return True
    if previous.done or previous.count >= MAX_ATTEMPTS:
        return False
    if previous.pending and (
        due.window is None or not previous.allows(due.window, now, send_margin)
    ):
        return False
    return now.astimezone(UTC) - previous.last.astimezone(UTC) >= RETRY_GAP


def next_attempt(previous: Attempts | None, due: Due, now: datetime) -> Attempts:
    """Return the record of the attempt that starts now, before its ending is known."""
    if previous is None or previous.day != due.day:
        return Attempts(due.day, 1, now, done=False)
    pending = previous.pending
    if pending and pending.deferred is None:
        pending = replace(pending, deferred=True)
    return Attempts(due.day, previous.count + 1, now, done=False, pending=pending)


def attempts_path(ledger: Path, account: str) -> Path:
    """Return the account's attempts file, beside its ledger.

    What was tried belongs to the ledger it was tried with: a retry that
    waits for a dividend stays bound to it when another folder changes.
    """
    return ledger.with_name(f'{ledger.name}.{account}.scheduled.json')


def waits_path(ledger: Path, account: str) -> Path:
    """Return where the waits for the Gateway are kept, beside the ledger."""
    return ledger.with_name(f'{ledger.name}.{account}.waits.json')


def former_attempts_path(locks: Path, account: str) -> Path:
    """Return where earlier versions kept the attempts file, beside the run lock."""
    return locks / f'{account}.scheduled.json'


def tick_lock_path(locks: Path, account: str) -> Path:
    """Return the lock that one tick holds from reading the attempts to writing them."""
    return locks / f'{account}.scheduled.lock'


def read_attempts(path: Path) -> dict[Job, Attempts]:
    """Read the attempts file; one that is not there holds none.

    A link is refused, even one that leads nowhere: it is not what a tick
    writes, and taking a broken one as no file would start a job again.
    """
    if path.is_symlink():
        message = 'the attempts file is a link; look at it and delete it'
        raise AttemptsFileError(message)
    try:
        text = path.read_bytes().decode('utf-8')
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as error:
        message = 'the attempts file cannot be read (not UTF-8); look at the log and delete it'
        raise AttemptsFileError(message) from error
    try:
        return {
            Job(job): _entry(Job(job), entry)
            for job, entry in _object(json.loads(text)).items()
        }
    except (ValueError, TypeError, KeyError) as error:
        message = (
            f'the attempts file cannot be read ({type(error).__name__}); '
            'look at the log and delete it'
        )
        raise AttemptsFileError(message) from error


def _object(raw: object) -> dict[str, object]:
    """Return a JSON object, refusing anything else; JSON's keys are text."""
    if not isinstance(raw, dict):
        message = 'not an object'
        raise TypeError(message)
    return cast('dict[str, object]', raw)


def _entry(job: Job, raw: object) -> Attempts:
    """Read one job's record, refusing any field of the wrong type or range."""
    entry = _object(raw)
    if set(entry) - {'pending'} != {'day', 'count', 'last', 'done'}:
        message = 'a record without exactly day, count, last and done'
        raise TypeError(message)
    day, count, last, done = entry['day'], entry['count'], entry['last'], entry['done']
    if not (isinstance(day, str) and isinstance(last, str)):
        message = 'day and last must be text'
        raise TypeError(message)
    if not (type(count) is int and 1 <= count <= MAX_ATTEMPTS):
        message = f'count must be a whole number from 1 to {MAX_ATTEMPTS}'
        raise ValueError(message)
    if type(done) is not bool:
        message = 'done must be true or false'
        raise TypeError(message)
    moment = datetime.fromisoformat(last)
    if moment.utcoffset() is None:
        message = 'a time without a time zone'
        raise ValueError(message)
    attempt = Attempts(date.fromisoformat(day), count, moment, done=done)
    if 'pending' not in entry:
        return attempt
    return replace(attempt, pending=_pending(job, attempt, _object(entry['pending'])))


def _pending(
    job: Job, attempt: Attempts, pending: dict[str, object]
) -> PendingDividend:
    """Refuse a malformed retry instead of treating it as an ordinary run."""
    if (
        job is not Job.RUN
        or attempt.done
        or set(pending) != {'fill', 'contracts', 'deferred'}
    ):
        message = 'invalid pending dividend record'
        raise ValueError(message)
    fill, contracts, deferred = (
        pending['fill'],
        pending['contracts'],
        pending['deferred'],
    )
    if not isinstance(fill, str) or date.fromisoformat(fill) <= attempt.day:
        message = 'the fill must follow the evaluation day'
        raise ValueError(message)
    if deferred is not None and type(deferred) is not bool:
        message = 'deferred must be true, false or null'
        raise TypeError(message)
    if deferred and attempt.count < MAX_ATTEMPTS - 1:
        message = 'only the last retry can be deferred'
        raise ValueError(message)
    if (
        not isinstance(contracts, list)
        or not contracts
        or any(
            type(item) is not int or item <= 0
            for item in cast('list[object]', contracts)
        )
    ):
        message = 'expected positive contract ids'
        raise ValueError(message)
    ids = frozenset(cast('list[int]', contracts))
    if deferred is None and (attempt.count != MAX_ATTEMPTS - 1 or len(ids) != 1):
        message = 'only a second attempt for one missing event can be unresolved'
        raise ValueError(message)
    return PendingDividend(date.fromisoformat(fill), ids, deferred=deferred)


def _record(entry: Attempts) -> dict[str, object]:
    """Keep the four original fields for jobs without a pending dividend."""
    record: dict[str, object] = {
        'day': entry.day.isoformat(),
        'count': entry.count,
        'last': entry.last.isoformat(),
        'done': entry.done,
    }
    if entry.pending:
        record['pending'] = {
            'fill': entry.pending.fill.isoformat(),
            'contracts': sorted(entry.pending.contracts),
            'deferred': entry.pending.deferred,
        }
    return record


def write_attempts(path: Path, attempts: dict[Job, Attempts]) -> None:
    """Replace the attempts file in one step, so a crash leaves the old or the new."""
    text = json.dumps(
        {job.value: _record(entry) for job, entry in sorted(attempts.items())},
        indent=2,
    )
    replace_file(path, text)


def replace_file(path: Path, text: str) -> None:
    """Write a file of the schedule in one step, for the owner alone."""
    descriptor, name = tempfile.mkstemp(
        prefix=f'.{path.name}.', suffix='.partial', dir=path.parent
    )
    partial = Path(name)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
            file.write(text + '\n')
            file.flush()
            os.fsync(file.fileno())
        partial.replace(path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            partial.unlink()


@dataclass(frozen=True, slots=True)
class Agent:
    """Where the launchd agent runs the tick from; all paths absolute."""

    uv: Path
    project: Path
    """The repository's root, which holds the `.env` file."""
    config: Path
    account: str
    log: Path


def label(config: Path, account: str) -> str:
    """Return the agent's launchd label, named after the configuration file.

    The file's name, not the account id: the label and the file's path show
    in `launchctl`, so a path that holds the account id is refused, and the
    messages do not repeat the name.
    """
    if account.casefold() in str(config).casefold():
        message = (
            "the configuration file's path holds the account id, which launchd "
            'would show; rename or move the file'
        )
        raise ValueError(message)
    if not _STEM.fullmatch(config.stem):
        message = (
            'the configuration file must be named with 1 to 40 letters, digits '
            'and hyphens before its extension'
        )
        raise ValueError(message)
    return LABEL_PREFIX + config.stem


def launch_agent(agent: Agent) -> bytes:
    """Return the launchd property list that starts a tick every `TICK_SECONDS`.

    launchd starts no second tick while one runs. While the machine sleeps
    no tick starts, and none is made up on wake; the next comes at most
    `TICK_SECONDS` later. The log is the owner's alone.
    """
    for path in (agent.uv, agent.project, agent.config, agent.log):
        if not path.is_absolute():
            message = f'{path} is not an absolute path'
            raise ValueError(message)
    plist = {
        'Label': label(agent.config, agent.account),
        'ProgramArguments': [
            str(agent.uv),
            'run',
            '--locked',
            'python',
            '-m',
            'quant_trading',
            'scheduled',
            '--config',
            str(agent.config),
        ],
        'WorkingDirectory': str(agent.project),
        'EnvironmentVariables': {
            'PATH': f'{agent.uv.parent}{os.pathsep}{_SYSTEM_PATH}',
        },
        'StartInterval': TICK_SECONDS,
        'RunAtLoad': True,
        'StandardOutPath': str(agent.log),
        'StandardErrorPath': str(agent.log),
        'Umask': 0o077,
    }
    return plistlib.dumps(plist)
