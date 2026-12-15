"""When a timer starts `settle` and `run` without the owner (design section 4.7)."""

import dataclasses
import plistlib
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quant_trading.run import scheduled
from quant_trading.run.schedule import Frequency, sessions_near
from quant_trading.run.scheduled import (
    MAX_ATTEMPTS,
    RETRY_GAP,
    Agent,
    Attempts,
    AttemptsFileError,
    Due,
    Job,
    due_job,
    launch_agent,
    next_attempt,
    read_attempts,
    should_start,
    write_attempts,
)

ET = ZoneInfo('America/New_York')
TWO_MINUTES = timedelta(minutes=2)
FRIDAY, MONDAY, TUESDAY = date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15)
CHRISTMAS_EVE = date(2026, 12, 24)
"""The exchange closes at 13:00 on 2026-12-24 and stays closed on the 25th."""


def at(day: date, clock: str) -> datetime:
    """Return a moment on `day`, given as New York time."""
    return datetime.combine(day, time.fromisoformat(clock), tzinfo=ET)


def due(moment: datetime, frequency: Frequency = Frequency.DAILY) -> Due | None:
    """Return the job due at a moment on the exchange's calendar."""
    return due_job(
        moment, sessions_near(moment), frequency=frequency, cutoff_lead=TWO_MINUTES
    )


@pytest.mark.parametrize(
    ('moment', 'expected'),
    [
        (at(MONDAY, '09:40'), None),
        (at(MONDAY, '09:41'), Due(Job.SETTLE, MONDAY)),
        (at(MONDAY, '15:59'), Due(Job.SETTLE, MONDAY)),
        (at(MONDAY, '16:00'), None),
        (at(MONDAY, '16:11'), None),
        (at(MONDAY, '16:12'), Due(Job.RUN, MONDAY)),
        (at(TUESDAY, '03:00'), Due(Job.RUN, MONDAY)),
        (at(TUESDAY, '09:27'), Due(Job.RUN, MONDAY)),
        (at(TUESDAY, '09:28'), None),
        (at(date(2026, 12, 12), '12:00'), Due(Job.RUN, FRIDAY)),
        (at(CHRISTMAS_EVE, '13:11'), None),
        (at(CHRISTMAS_EVE, '13:12'), Due(Job.RUN, CHRISTMAS_EVE)),
        (at(date(2026, 12, 25), '09:45'), Due(Job.RUN, CHRISTMAS_EVE)),
    ],
)
def test_jobs_fall_due_by_the_exchange_calendar(moment: datetime, expected: Due | None):
    """Settle in a session from 11 minutes after the open, run from 12 after a close to the cutoff."""
    assert due(moment) == expected


def test_a_weekly_strategy_runs_only_after_the_last_session_of_its_week():
    """On a Monday evening the weekly rebalance's cutoff has passed: no run."""
    assert due(at(MONDAY, '16:30'), Frequency.WEEKLY) is None
    assert due(at(FRIDAY, '16:12'), Frequency.WEEKLY) == Due(Job.RUN, FRIDAY)
    assert due(at(MONDAY, '09:41'), Frequency.WEEKLY) == Due(Job.SETTLE, MONDAY)


def test_the_time_zone_of_the_moment_does_not_matter():
    """The same instant in Tokyo time finds the same job."""
    tokyo = at(MONDAY, '16:12').astimezone(ZoneInfo('Asia/Tokyo'))
    assert due(tokyo) == Due(Job.RUN, MONDAY)


def test_a_moment_without_a_time_zone_is_refused():
    """A naive time would be read as the machine's own zone."""
    with pytest.raises(ValueError, match='time zone'):
        due_job(
            datetime(2026, 12, 14, 16, 12),  # noqa: DTZ001 - the point of the test
            [],
            frequency=Frequency.DAILY,
            cutoff_lead=TWO_MINUTES,
        )


NOW = at(MONDAY, '16:12')
RUN_MONDAY = Due(Job.RUN, MONDAY)


@pytest.mark.parametrize(
    ('previous', 'now', 'starts'),
    [
        (None, NOW, True),
        (Attempts(FRIDAY, 1, NOW - timedelta(days=3), done=True), NOW, True),
        (Attempts(MONDAY, 1, NOW, done=True), NOW + timedelta(hours=2), False),
        (Attempts(MONDAY, 1, NOW, done=False), NOW + RETRY_GAP, True),
        (Attempts(MONDAY, 1, NOW, done=False), NOW + RETRY_GAP / 2, False),
        (Attempts(MONDAY, MAX_ATTEMPTS, NOW, done=False), NOW + RETRY_GAP, False),
        (Attempts(MONDAY, 1, NOW, done=False), NOW - timedelta(hours=1), False),
        (Attempts(TUESDAY, 1, NOW + timedelta(days=1), done=True), NOW, False),
        (Attempts(TUESDAY, 1, NOW + timedelta(days=1), done=False), NOW, False),
    ],
)
def test_a_job_starts_once_a_day_and_again_after_a_failure(
    previous: Attempts | None, now: datetime, *, starts: bool
):
    """Once per day, a retry after the gap, at most three attempts, never backwards.

    A record of a later day means the clock went back across days: nothing
    starts, and the later record is not overwritten.
    """
    assert should_start(previous, RUN_MONDAY, now) is starts


def test_the_count_starts_again_on_a_new_day():
    """Attempts of an earlier day do not count against a new one."""
    earlier = Attempts(FRIDAY, MAX_ATTEMPTS, NOW - timedelta(days=3), done=False)
    assert next_attempt(earlier, RUN_MONDAY, NOW) == Attempts(
        MONDAY, 1, NOW, done=False
    )
    second = next_attempt(Attempts(MONDAY, 1, NOW, done=False), RUN_MONDAY, NOW)
    assert second.count == 2


def test_the_attempts_file_is_written_and_read_back(tmp_path: Path):
    """What is written is what is read; a file that is not there holds nothing."""
    path = tmp_path / 'DU0000001.scheduled.json'
    assert read_attempts(path) == {}
    attempts = {
        Job.RUN: Attempts(MONDAY, 2, NOW, done=False),
        Job.SETTLE: Attempts(MONDAY, 1, at(MONDAY, '09:41'), done=True),
    }
    write_attempts(path, attempts)
    assert read_attempts(path) == attempts
    assert [item.name for item in tmp_path.iterdir()] == [path.name]


@pytest.mark.parametrize(
    'text',
    [
        'not json',
        '[]',
        '{"run": {"day": "2026-12-14"}}',
        '{"walk": {"day": "2026-12-14", "count": 1, "last": "2026-12-14T21:12:00+00:00", "done": true}}',
        '{"run": {"day": "2026-12-14", "count": 1, "last": "2026-12-14T21:12:00", "done": true}}',
        '{"run": {"day": "2026-12-14", "count": 1, "last": "2026-12-14T21:12:00+00:00", "done": "false"}}',
        '{"run": {"day": "2026-12-14", "count": -1, "last": "2026-12-14T21:12:00+00:00", "done": null}}',
        '{"run": {"day": "2026-12-14", "count": 0, "last": "2026-12-14T21:12:00+00:00", "done": false}}',
        '{"run": {"day": "2026-12-14", "count": 4, "last": "2026-12-14T21:12:00+00:00", "done": false}}',
        '{"run": {"day": "2026-12-14", "count": 1.0, "last": "2026-12-14T21:12:00+00:00", "done": false}}',
        '{"run": {"day": "2026-12-14", "count": true, "last": "2026-12-14T21:12:00+00:00", "done": false}}',
        '{"run": {"day": 20261214, "count": 1, "last": "2026-12-14T21:12:00+00:00", "done": false}}',
        '{"run": {"day": "2026-12-14", "count": 1, "last": "2026-12-14T21:12:00+00:00", "done": false, "x": 1}}',
        '{"run": []}',
    ],
)
def test_an_attempts_file_that_cannot_be_read_is_refused(tmp_path: Path, text: str):
    """A broken or loosely typed file stops the tick instead of being guessed at."""
    path = tmp_path / 'attempts.json'
    path.write_text(text, encoding='utf-8')
    with pytest.raises(AttemptsFileError, match='cannot be read'):
        read_attempts(path)


AGENT = Agent(
    uv=Path('/opt/homebrew/bin/uv'),
    project=Path('/Users/owner/quant-trading'),
    config=Path('/Users/owner/quant-trading/config/paper.toml'),
    account='DU0000001',
    log=Path('/Users/owner/quant-trading/reports/scheduled.log'),
)


def test_the_launch_agent_starts_a_tick_every_five_minutes():
    """The property list names the command, the folder, the log and the interval."""
    plist = plistlib.loads(launch_agent(AGENT))
    assert plist['Label'] == 'io.github.lachimere.quant-trading.paper'
    assert plist['ProgramArguments'] == [
        '/opt/homebrew/bin/uv',
        'run',
        '--locked',
        'python',
        '-m',
        'quant_trading',
        'scheduled',
        '--config',
        '/Users/owner/quant-trading/config/paper.toml',
    ]
    assert plist['WorkingDirectory'] == '/Users/owner/quant-trading'
    assert plist['StartInterval'] == scheduled.TICK_SECONDS == 300
    assert plist['StandardOutPath'] == plist['StandardErrorPath'] == str(AGENT.log)
    assert plist['Umask'] == 0o077
    assert plist['EnvironmentVariables']['PATH'].startswith('/opt/homebrew/bin:')
    assert 'StartCalendarInterval' not in plist


def test_the_launch_agent_refuses_a_relative_path_and_an_odd_file_name():
    """A relative path would depend on where launchd starts; a label must be plain."""
    with pytest.raises(ValueError, match='absolute'):
        launch_agent(dataclasses.replace(AGENT, uv=Path('uv')))
    odd = AGENT.config.with_name('my paper.toml')
    with pytest.raises(ValueError, match='letters, digits'):
        launch_agent(dataclasses.replace(AGENT, config=odd))


def test_the_launch_agent_refuses_a_file_named_after_the_account():
    """The label shows in `launchctl list`, so it must not carry the account id."""
    named = AGENT.config.with_name('du0000001-paper.toml')
    with pytest.raises(ValueError, match='account id'):
        launch_agent(dataclasses.replace(AGENT, config=named))
