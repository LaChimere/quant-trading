"""The record of the ticks' waits for IB Gateway (design section 4.7).

A Gateway that is logged out has closed its port. A tick that finds it
closed starts nothing, and the job keeps its attempts. The waits are kept in
a file beside the ledger, so that `status` can show the one under way and
`paper-readiness` how often the machine needed somebody. The file decides
nothing: the ticks go by the port.
"""

import json
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import cast
lazy from pathlib import Path

from quant_trading.run.report import eastern
from quant_trading.run.scheduled import Job, replace_file

_TIMES = ('since', 'seen', 'latest')
_FIELDS = {'job', 'day', *_TIMES, 'reason', 'until', 'missed'}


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
    latest: datetime
    """The last moment at which the job could start."""
    reason: str
    """What the port did, such as `refused the connection`."""
    until: datetime | None = None
    """When the port was open again, or `latest` when it was not; None while waiting."""
    missed: bool = False

    def lasted(self, now: datetime) -> timedelta:
        """Return how long it took, or has taken so far."""
        return (self.until or max(self.since, min(now, self.latest))) - self.since

    @property
    def name(self) -> str:
        """Name the job, as the log does."""
        return f'{self.job} for {self.day}'


def waits_path(ledger: Path, account: str) -> Path:
    """Return where the waits of an account are kept, beside its ledger."""
    return ledger.with_name(f'{ledger.name}.{account}.waits.json')


def _wait(raw: object) -> Wait:
    if not isinstance(raw, dict) or set(cast('dict[str, object]', raw)) != _FIELDS:
        message = 'not a wait'
        raise TypeError(message)
    entry = cast('dict[str, object]', raw)
    texts = [entry[name] for name in ('job', 'day', 'reason', *_TIMES)]
    until, missed = entry['until'], entry['missed']
    if (
        not all(isinstance(text, str) for text in texts)
        or not (until is None or isinstance(until, str))
        or type(missed) is not bool
    ):
        message = 'a value of the wrong type'
        raise TypeError(message)
    job, day, reason, *times = cast('list[str]', texts)
    since, seen, latest = (datetime.fromisoformat(text) for text in times)
    end = None if until is None else datetime.fromisoformat(until)
    if any(
        moment.utcoffset() is None for moment in (since, seen, latest, end or since)
    ):
        message = 'a time without a time zone'
        raise ValueError(message)
    return Wait(
        Job(job),
        date.fromisoformat(day),
        since,
        seen,
        latest,
        reason,
        end,
        missed=missed,
    )


def _parsed(text: str) -> list[Wait]:
    raw = json.loads(text)
    if not isinstance(raw, list):
        message = 'not a list'
        raise TypeError(message)
    return [_wait(entry) for entry in cast('list[object]', raw)]


def read_waits(path: Path) -> list[Wait]:
    """Return the waits, oldest first; none when there is no file."""
    try:
        return _parsed(path.read_bytes().decode('utf-8'))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as error:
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
            'latest': wait.latest.isoformat(),
            'reason': wait.reason,
            'until': None if wait.until is None else wait.until.isoformat(),
            'missed': wait.missed,
        }
        for wait in waits
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, json.dumps(rows, indent=2))


def under_way(waits: list[Wait]) -> list[Wait]:
    """Return the waits that have not ended."""
    return [wait for wait in waits if wait.until is None]


def overdue(waits: list[Wait], now: datetime) -> list[Wait]:
    """Return the open waits whose last moment has passed, ended there as missed."""
    return [
        replace(wait, until=wait.latest, missed=True)
        for wait in under_way(waits)
        if now >= wait.latest
    ]


def length(duration: timedelta) -> str:
    """Write a duration in hours and minutes."""
    minutes = int(duration.total_seconds()) // 60
    return f'{minutes // 60} h {minutes % 60} min'


def missed_text(wait: Wait) -> str:
    """Say what was missed, why, and since when."""
    return (
        f'missed: {wait.name}: the port of the Gateway {wait.reason} at every look '
        f'from {eastern(wait.since)} to {eastern(wait.seen)}; the job could start '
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
    return [
        (
            f'Gateway waits: {len(waits)} ({len(under_way(waits))} under way, '
            f'{len(missed)} missed), {length(total)} in all, longest '
            f'{length(longest.lasted(now))}: {longest.name}, '
            f'{eastern(longest.since)} to {end}'
        ),
        *(missed_text(wait) for wait in missed),
    ]
