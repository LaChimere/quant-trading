"""The record of the ticks' waits for IB Gateway (design section 4.7).

A Gateway that is logged out has closed its port. A tick that finds it
closed starts nothing, and the job keeps its attempts. The waits are kept in
a file beside the ledger, so that `status` can show the one under way and
`paper-readiness` how often the machine needed somebody. The file decides
nothing: the ticks go by the port, and whatever is wrong with the file holds
back no job.
"""

import json
import os
import stat
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import cast
lazy from collections.abc import Callable
lazy from pathlib import Path

from quant_trading.run.report import eastern
from quant_trading.run.scheduled import Job, replace_file

MAX_BYTES = 1_000_000
"""Thousands of waits; a larger file is not one this program wrote."""
_MAX_REASON = 100
_TIMES = ('since', 'seen', 'login_by', 'latest')
_FIELDS = {
    'job',
    'day',
    *_TIMES,
    'reason',
    'settings',
    'until',
    'missed',
    'recorded',
}


class WaitsFileError(ValueError):
    """The record cannot be read; the message says why, without a path."""


@dataclass(frozen=True, slots=True)
class Wait:
    """One job of one day that waited because the Gateway's port was closed."""

    job: Job
    day: date
    since: datetime
    seen: datetime
    """The last look that found the port closed; the machine may have slept since."""
    login_by: datetime
    """After a login before this moment a tick still comes and has time to finish."""
    latest: datetime
    """The job's own last moment: a session's close, or a run's cutoff."""
    reason: str
    """What the port did, such as `refused the connection`."""
    settings: str
    """The trading hash the job would have run with."""
    until: datetime | None = None
    """When the port was open again, or `latest` when it was not; None while waiting."""
    missed: bool = False
    recorded: bool = False
    """The ledger holds the failed job of a miss; asked again until it does."""

    def __post_init__(self) -> None:
        """Refuse times that contradict each other or that cannot be shown."""
        end = self.latest if self.until is None else self.until
        times = (self.since, self.seen, self.login_by, self.latest, end)
        if any(moment.utcoffset() is None for moment in times):
            message = 'a time without a time zone'
            raise ValueError(message)
        for moment in times:
            eastern(moment)
        if not (
            self.since <= self.seen <= self.latest
            and self.since <= end <= self.latest
            and self.login_by <= self.latest
        ):
            message = 'times out of order'
            raise ValueError(message)
        if (self.missed and self.until != self.latest) or (
            self.recorded and not self.missed
        ):
            message = 'an end that contradicts itself'
            raise ValueError(message)
        if not self.reason.isprintable() or len(self.reason) > _MAX_REASON:
            message = 'a reason that is not one line'
            raise ValueError(message)

    def lasted(self, now: datetime) -> timedelta:
        """Return how long it took, or has taken so far."""
        return (self.until or max(self.since, min(now, self.latest))) - self.since

    @property
    def name(self) -> str:
        """Name the job, as the log does."""
        return f'{self.job} for {self.day}'


def _wait(raw: object) -> Wait:
    if not isinstance(raw, dict) or set(cast('dict[str, object]', raw)) != _FIELDS:
        message = 'not a wait'
        raise TypeError(message)
    entry = cast('dict[str, object]', raw)
    texts = [entry[name] for name in ('job', 'day', 'reason', 'settings', *_TIMES)]
    until, missed, recorded = entry['until'], entry['missed'], entry['recorded']
    if (
        not all(isinstance(text, str) for text in texts)
        or not (until is None or isinstance(until, str))
        or type(missed) is not bool
        or type(recorded) is not bool
    ):
        message = 'a value of the wrong type'
        raise TypeError(message)
    job, day, reason, settings, *times = cast('list[str]', texts)
    since, seen, login_by, latest = (datetime.fromisoformat(text) for text in times)
    return Wait(
        Job(job),
        date.fromisoformat(day),
        since,
        seen,
        login_by,
        latest,
        reason,
        settings,
        None if until is None else datetime.fromisoformat(until),
        missed=missed,
        recorded=recorded,
    )


def _parsed(text: str) -> list[Wait]:
    raw = json.loads(text)
    if not isinstance(raw, list):
        message = 'not a list'
        raise TypeError(message)
    return [_wait(entry) for entry in cast('list[object]', raw)]


def _bytes(path: Path) -> bytes:
    """Read a regular file of a bounded size, without waiting on anything else.

    A link is not followed, and a pipe is not waited for: opening one without
    a writer would hold the tick, and with it every later one.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as file:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            message = 'not a regular file'
            raise ValueError(message)
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        message = 'too large'
        raise ValueError(message)
    return raw


def read_waits(path: Path) -> list[Wait]:
    """Return the waits, oldest first; none when there is no file."""
    try:
        return _parsed(_bytes(path).decode('utf-8'))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
        message = (
            'the record of waits for the Gateway cannot be read '
            f'({type(error).__name__}); look at it and move it away'
        )
        raise WaitsFileError(message) from error


def write_waits(path: Path, waits: list[Wait]) -> None:
    """Replace the record in one step."""
    rows = [
        {
            'job': wait.job.value,
            'day': wait.day.isoformat(),
            'since': wait.since.isoformat(),
            'seen': wait.seen.isoformat(),
            'login_by': wait.login_by.isoformat(),
            'latest': wait.latest.isoformat(),
            'reason': wait.reason,
            'settings': wait.settings,
            'until': None if wait.until is None else wait.until.isoformat(),
            'missed': wait.missed,
            'recorded': wait.recorded,
        }
        for wait in waits
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, json.dumps(rows, indent=2))


def under_way(waits: list[Wait]) -> list[Wait]:
    """Return the waits that have not ended."""
    return [wait for wait in waits if wait.until is None]


class WaitRecord:
    """The waits of one account during one tick, and the file they are kept in.

    Nothing that is wrong with the file reaches the caller. One that cannot
    be read is left for somebody to look at, and the tick goes on without it.
    """

    def __init__(self, path: Path, say: Callable[[str], None]) -> None:
        """Read the file; `say` shows what went wrong with it."""
        self._path, self._say = path, say
        self._waits: list[Wait] = []
        self._problem = ''
        try:
            self._waits = read_waits(path)
        except WaitsFileError as error:
            self._problem = str(error)

    def _keep(self, index: int, wait: Wait) -> None:
        self._waits[index] = wait
        self._write()

    def _write(self) -> None:
        if self._problem:
            return
        try:
            write_waits(self._path, self._waits)
        except OSError as error:
            kind = type(error).__name__
            self._say(f'warning: a wait for the Gateway is not recorded: {kind}')

    def warn(self) -> None:
        """Show that the file cannot be read, when a job is due."""
        if self._problem:
            self._say(f'warning: {self._problem}')

    def closed(self, wait: Wait) -> bool:
        """Record a look that found the port closed; tell whether a wait began.

        The wait it belongs to may just have been ended by a look that found
        the port open, before the connection itself was refused.
        """
        for index, known in enumerate(self._waits):
            if (known.job, known.day) == (wait.job, wait.day) and (
                known.until is None or (not known.missed and known.until >= wait.since)
            ):
                # A changed cutoff or a clock set back moves no kept time.
                seen = max(known.seen, min(wait.seen, known.latest))
                self._keep(index, replace(known, seen=seen, until=None))
                return False
        self._waits.append(wait)
        self._write()
        return True

    def opened(self, now: datetime) -> None:
        """Record that the port is open again, if a job waited for it."""
        for index, wait in enumerate(self._waits):
            if wait.until is None:
                until = max(wait.seen, min(now, wait.latest))
                self._keep(index, replace(wait, until=until))
                self._say(
                    'the port of the Gateway is open again after '
                    f'{length(until - wait.since)}: {wait.name}'
                )

    def expire(self, now: datetime) -> list[Wait]:
        """End the open waits whose last moment has passed; return them as missed."""
        missed: list[Wait] = []
        for index, wait in enumerate(self._waits):
            if wait.until is None and now >= wait.latest:
                missed.append(replace(wait, until=wait.latest, missed=True))
                self._keep(index, missed[-1])
        return missed

    def unrecorded(self) -> list[Wait]:
        """Return the misses the ledger is not known to hold yet."""
        return [wait for wait in self._waits if wait.missed and not wait.recorded]

    def recorded(self, wait: Wait) -> None:
        """Note that the ledger holds a miss."""
        self._keep(self._waits.index(wait), replace(wait, recorded=True))

    def needs_a_tick(self, now: datetime) -> bool:
        """Tell whether a tick has something to do here although no job is due."""
        return bool(self.unrecorded()) or any(
            now >= wait.latest for wait in under_way(self._waits)
        )


def length(duration: timedelta) -> str:
    """Write a duration in hours and minutes."""
    minutes = int(duration.total_seconds()) // 60
    return f'{minutes // 60} h {minutes % 60} min'


def missed_text(wait: Wait) -> str:
    """Say what was missed, why, and since when."""
    return (
        f'missed: {wait.name}: the port of the Gateway {wait.reason} at every look '
        f'from {eastern(wait.since)} to {eastern(wait.seen)}; the job had to be done '
        f'before {eastern(wait.latest)}'
    )


def summary(waits: list[Wait], now: datetime) -> list[str]:
    """Return what the paper report says of them: a total, then what was missed."""
    waits = [wait for wait in waits if wait.since <= now]
    if not waits:
        return ['Gateway waits: none']
    longest = max(waits, key=lambda wait: wait.lasted(now))
    total = sum((wait.lasted(now) for wait in waits), timedelta(0))
    end = 'now' if longest.until is None else eastern(longest.until)
    missed = [wait for wait in waits if wait.missed]
    unrecorded = sum(not wait.recorded for wait in missed)
    pending = f', {unrecorded} of them not in the ledger yet' if unrecorded else ''
    return [
        (
            f'Gateway waits: {len(waits)} ({len(under_way(waits))} under way, '
            f'{len(missed)} missed{pending}), {length(total)} in all, longest '
            f'{length(longest.lasted(now))}: {longest.name}, '
            f'{eastern(longest.since)} to {end}'
        ),
        *(missed_text(wait) for wait in missed),
    ]
