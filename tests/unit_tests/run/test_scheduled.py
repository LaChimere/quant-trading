"""When a timer starts `settle` and `run` without the owner (design section 4.7)."""

import dataclasses
import json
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


ANY = datetime(2026, 1, 1, tzinfo=ET)
"""A job's last moment is not compared; it has a test of its own."""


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
        (at(MONDAY, '09:41'), Due(Job.SETTLE, MONDAY, ANY)),
        (at(MONDAY, '15:59'), Due(Job.SETTLE, MONDAY, ANY)),
        (at(MONDAY, '16:00'), None),
        (at(MONDAY, '16:11'), None),
        (at(MONDAY, '16:12'), Due(Job.RUN, MONDAY, ANY)),
        (at(TUESDAY, '03:00'), Due(Job.RUN, MONDAY, ANY)),
        (at(TUESDAY, '09:27'), Due(Job.RUN, MONDAY, ANY)),
        (at(TUESDAY, '09:28'), None),
        (at(date(2026, 12, 12), '12:00'), Due(Job.RUN, FRIDAY, ANY)),
        (at(CHRISTMAS_EVE, '13:11'), None),
        (at(CHRISTMAS_EVE, '13:12'), Due(Job.RUN, CHRISTMAS_EVE, ANY)),
        (at(date(2026, 12, 25), '09:45'), Due(Job.RUN, CHRISTMAS_EVE, ANY)),
    ],
)
def test_jobs_fall_due_by_the_exchange_calendar(moment: datetime, expected: Due | None):
    """Settle in a session from 11 minutes after the open, run from 12 after a close to the cutoff."""
    assert due(moment) == expected


def test_a_job_can_start_until_the_close_or_the_cutoff():
    """That is how long it waits for a Gateway that is logged out."""
    for moment, latest in (
        (at(MONDAY, '09:41'), at(MONDAY, '16:00')),
        (at(MONDAY, '16:12'), at(TUESDAY, '09:28')),
        (at(FRIDAY, '16:12'), at(MONDAY, '09:28')),
        (at(CHRISTMAS_EVE, '09:41'), at(CHRISTMAS_EVE, '13:00')),
        (at(CHRISTMAS_EVE, '13:12'), at(date(2026, 12, 28), '09:28')),
    ):
        found = due(moment)
        assert found is not None
        assert found.latest == latest


def test_the_owner_is_told_a_time_that_leaves_a_tick_and_time_to_finish():
    """Five minutes to the next tick, five for the job, and a run's send margin."""
    margin = timedelta(seconds=30)
    for moment, login_by in (
        (at(MONDAY, '09:41'), at(MONDAY, '15:50')),
        (at(MONDAY, '16:12'), at(TUESDAY, '09:17:30')),
    ):
        found = due(moment)
        assert found is not None
        assert found.login_by(margin) == login_by


def test_a_weekly_strategy_runs_only_after_the_last_session_of_its_week():
    """On a Monday evening the weekly rebalance's cutoff has passed: no run."""
    assert due(at(MONDAY, '16:30'), Frequency.WEEKLY) is None
    assert due(at(FRIDAY, '16:12'), Frequency.WEEKLY) == Due(Job.RUN, FRIDAY, ANY)
    assert due(at(MONDAY, '09:41'), Frequency.WEEKLY) == Due(Job.SETTLE, MONDAY, ANY)


def test_the_time_zone_of_the_moment_does_not_matter():
    """The same instant in Tokyo time finds the same job."""
    tokyo = at(MONDAY, '16:12').astimezone(ZoneInfo('Asia/Tokyo'))
    assert due(tokyo) == Due(Job.RUN, MONDAY, ANY)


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
RUN_MONDAY = Due(Job.RUN, MONDAY, ANY)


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
    attempts = {} if previous is None else {Job.RUN: previous}
    assert should_start(attempts, RUN_MONDAY, now) is starts


def test_a_clock_that_went_back_past_another_job_starts_nothing():
    """A settle recorded on Tuesday stops Monday's run from starting again."""
    settled = Attempts(TUESDAY, 1, at(TUESDAY, '09:41'), done=True)
    assert not should_start({Job.SETTLE: settled}, RUN_MONDAY, NOW)
    earlier = Attempts(FRIDAY, 1, at(FRIDAY, '09:41'), done=True)
    assert should_start({Job.SETTLE: earlier}, RUN_MONDAY, NOW)


def test_a_link_and_a_file_that_is_not_text_are_refused(tmp_path: Path):
    """A dangling link is not taken as no file, and bytes that are not UTF-8 say what to do."""
    link = tmp_path / 'linked.json'
    link.symlink_to(tmp_path / 'nowhere.json')
    with pytest.raises(AttemptsFileError, match='link'):
        read_attempts(link)
    binary = tmp_path / 'binary.json'
    binary.write_bytes(b'\xff\xfe')
    with pytest.raises(AttemptsFileError, match='delete it'):
        read_attempts(binary)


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


@pytest.mark.parametrize(
    ('job', 'count', 'change'),
    [
        ('settle', 2, {}),
        ('run', 1, {}),
        ('run', 2, {'deferred': 1}),
        ('run', 1, {'deferred': None}),
        ('run', 3, {'deferred': None}),
        ('run', 2, {'deferred': None, 'contracts': [123, 456]}),
        ('run', 2, {'fill': '2026-12-11'}),
        ('run', 2, {'contracts': []}),
        ('run', 2, {'contracts': [True]}),
        ('run', 2, {'extra': True}),
    ],
)
def test_invalid_dividend_state_cannot_fall_back_to_an_ordinary_retry(
    tmp_path: Path, job: str, count: int, change: dict[str, object]
):
    """An invalid extension is a broken file, even with four valid base fields."""
    path = tmp_path / 'attempts.json'
    pending: dict[str, object] = {
        'fill': str(MONDAY),
        'deferred': True,
        'contracts': [123],
    }
    pending.update(change)
    entry: dict[str, object] = {
        'day': str(FRIDAY),
        'last': at(FRIDAY, '16:42').isoformat(),
        'count': count,
        'done': False,
        'pending': pending,
    }
    path.write_text(json.dumps({job: entry}))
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


@pytest.mark.parametrize(
    'name', ['du0000001-paper.toml', 'paper.DU0000001', 'DU0000001/paper.toml']
)
def test_the_launch_agent_refuses_a_path_that_holds_the_account_id(name: str):
    """Launchd shows the label and the arguments, so neither may carry the account id."""
    named = AGENT.config.parent / name
    with pytest.raises(ValueError, match='account id') as raised:
        launch_agent(dataclasses.replace(AGENT, config=named))
    assert 'DU0000001' not in str(raised.value)
