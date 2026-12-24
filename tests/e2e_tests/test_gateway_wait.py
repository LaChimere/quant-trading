"""Ticks while IB Gateway's port is closed, and after it (design section 4.7).

A Gateway that asks for a login has closed its port. The jobs of the
schedule then wait without using an attempt, until their last moment. The
tests of a single job start each tick as a process of its own.
"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Any
lazy from pathlib import Path

import pytest

from quant_trading.ledger.store import ORIGINAL_SCHEMA, Ledger, PaperJob
from quant_trading.orders.states import BatchState
from quant_trading.run import paper
from quant_trading.run.config import load_config
from quant_trading.run.lock import RunLock, lock_path
from quant_trading.run.scheduled import waits_path
from quant_trading.run.waits import MAX_BYTES, Wait, read_waits, summary
from tests.e2e_tests import command
from tests.e2e_tests.scenario import ACCOUNT, SPY, Ran, Scene, eastern, rising
from tests.e2e_tests.sim import run_auction, sent_orders
from tests.e2e_tests.test_paper_gate import FLIPS, Months, verdict, weeks
from tests.e2e_tests.test_rebalance import OPEN, batch_state
from tests.e2e_tests.test_reserve import SGOV, Rotation, run_with
from tests.e2e_tests.test_scheduled import (
    EVALUATION,
    FILL,
    FRIDAY,
    MONDAY,
    SATURDAY,
    attempts,
    attempts_file,
    dividend_scene,
)

REFUSED = 'refused the connection'
TUESDAY = date(2026, 12, 8)


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene after a rising week, with the Gateway logged out."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.control(gateway=REFUSED)
    return scene


def tick(scene: Scene, day: date, clock: str) -> Ran:
    """Start one tick, as launchd does."""
    scene.set_clock(eastern(day, clock))
    return scene.run('scheduled')


def clock(moment: datetime) -> str:
    """Write a moment as the tests give it, in Eastern time."""
    return f'{moment.astimezone(paper.REPORT_ZONE):%m-%d %H:%M}'


def waits(scene: Scene) -> list[tuple[str, str, str | None, bool]]:
    """Return the recorded waits: the job, the start and the end by the clock, a miss."""
    path = waits_path(scene.folder / 'state' / 'ledger.sqlite', ACCOUNT)
    return [
        (
            wait.name,
            clock(wait.since),
            None if wait.until is None else clock(wait.until),
            wait.missed,
        )
        for wait in read_waits(path)
    ]


def jobs(scene: Scene) -> list[tuple[str, date, bool]]:
    """Return the scheduled jobs the ledger has on record."""
    with closing(scene.ledger()) as ledger:
        return [(job.job, job.day, job.succeeded) for job in ledger.paper_jobs(ACCOUNT)]


def test_an_evening_waits_ten_hours_and_keeps_its_attempts(scene: Scene):
    """The owner logs in at night; the run goes on as if it were its first moment."""
    first = tick(scene, FRIDAY, '16:12')
    assert (first.status, len(first.output.splitlines())) == (0, 1)
    assert first.last_line == (
        'waiting: 2026-12-04 16:12:00 EST: run for 2026-12-04: the port of the '
        'Gateway refused the connection; log in before 2026-12-07 09:17:30 EST; the '
        'job has to be done before 2026-12-07 09:28:00 EST; no attempt is used'
    )
    for clock in ('16:17', '17:30', '23:55'):
        again = tick(scene, FRIDAY, clock)
        assert (again.status, again.output) == (0, ''), 'the log holds a wait once'
    assert attempts(scene) == {}
    shown = scene.run('status').output
    assert (
        'waiting for the Gateway: run for 2026-12-04, since 2026-12-04 16:12 EST: its '
        'port refused the connection; log in before 2026-12-07 09:17 EST; the job '
        'has to be done before 2026-12-07 09:28 EST'
    ) in shown
    assert 'run lock: free' in shown

    scene.control()
    ran = tick(scene, SATURDAY, '02:12')

    assert ran.status == 0, ran.output
    assert 'open again after 10 h 0 min: run for 2026-12-04' in ran.output
    assert 'attempt 1 of 3' in ran.output
    assert len(sent_orders(scene.sim)) == 1
    assert attempts(scene)['run']['count'] == 1
    assert waits(scene) == [('run for 2026-12-04', '12-04 16:12', '12-05 02:12', False)]
    assert 'waiting' not in scene.run('status').output


def test_a_gateway_that_stays_closed_makes_the_job_missed(scene: Scene):
    """After the cutoff the tick says what was missed, why, and since when."""
    tick(scene, FRIDAY, '16:12')
    assert tick(scene, MONDAY, '09:15').output == ''

    ran = tick(scene, MONDAY, '09:30')

    assert ran.status == 1
    assert ran.output.splitlines()[0] == (
        'missed: run for 2026-12-04: the port of the Gateway refused the connection '
        'at every look from 2026-12-04 16:12:00 EST to 2026-12-07 09:15:00 EST; the '
        'job had to be done before 2026-12-07 09:28:00 EST'
    )
    assert waits(scene) == [('run for 2026-12-04', '12-04 16:12', '12-07 09:28', True)]
    # It is said once, and the next job is not held back by it.
    assert tick(scene, MONDAY, '09:35').output == ''
    scene.control()
    assert (
        'settle for 2026-12-07, attempt 1 of 3' in tick(scene, MONDAY, '09:41').output
    )
    assert sent_orders(scene.sim) == []


def test_a_miss_is_on_the_ledger_as_a_failed_job(tmp_path: Path):
    """The checks must not take it for a gap in the records."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    assert tick(scene, FRIDAY, '09:41').status == 0
    scene.control(gateway=REFUSED)
    tick(scene, FRIDAY, '16:12')

    # The machine slept over the cutoff; the next tick finds another job due.
    ran = tick(scene, MONDAY, '09:41')

    assert ran.output.startswith('missed: run for 2026-12-04')
    assert 'waiting: 2026-12-07 09:41:00 EST: settle for 2026-12-07' in ran.output
    assert jobs(scene) == [('settle', FRIDAY, True), ('run', FRIDAY, False)]
    assert [wait[3] for wait in waits(scene)] == [True, False]


def test_a_first_job_that_is_missed_does_not_stop_the_schedule(scene: Scene):
    """The ledger is new, and nothing was ever started: a wait is all there is."""
    scene.control()
    scene.set_clock(eastern(FRIDAY, '15:00'))
    assert scene.run('settle').status == 0
    scene.control(gateway=REFUSED)
    tick(scene, FRIDAY, '16:12')
    assert 'missed: run for 2026-12-04' in tick(scene, MONDAY, '09:30').output
    scene.control()

    ran = tick(scene, MONDAY, '09:41')

    assert ran.status == 0, ran.output
    assert jobs(scene) == [('run', FRIDAY, False), ('settle', MONDAY, True)]


def test_two_waits_then_three_failures_stop_as_before(scene: Scene):
    """Only an attempt that reached IB counts, with the gap from its end."""
    tick(scene, FRIDAY, '16:12')
    tick(scene, FRIDAY, '16:17')
    scene.control(start_fails=True)
    for attempt, clock in ((1, '16:22'), (2, '16:52'), (3, '17:22')):
        ran = tick(scene, FRIDAY, clock)
        assert ran.status == 1
        assert f'attempt {attempt} of 3' in ran.output
        assert tick(scene, FRIDAY, clock[:-1] + '7').output == '', 'the gap is kept'
    scene.control()

    assert tick(scene, FRIDAY, '18:00').output == ''
    assert attempts(scene)['run']['count'] == 3
    assert sent_orders(scene.sim) == []


def test_a_retry_waits_as_well(scene: Scene):
    """The first attempt failed; the port closes before the second is due."""
    scene.control(start_fails=True)
    assert tick(scene, FRIDAY, '16:12').status == 1
    scene.control(gateway=REFUSED)
    assert tick(scene, FRIDAY, '16:20').output == '', 'nothing is due in the gap'
    assert 'waiting' in tick(scene, FRIDAY, '16:42').output
    assert attempts(scene)['run']['count'] == 1
    scene.control()

    assert 'attempt 2 of 3' in tick(scene, FRIDAY, '23:00').output
    assert len(sent_orders(scene.sim)) == 1


def test_a_morning_settling_waits_and_is_done_before_the_close(scene: Scene):
    """Its last moment is the close; the fill is read in the afternoon."""
    scene.control()
    assert tick(scene, FRIDAY, '16:12').status == 0
    run_auction(scene.sim, at=eastern(MONDAY, '09:30'), price=OPEN)
    scene.control(gateway='did not answer within 5 s')

    first = tick(scene, MONDAY, '09:41')
    assert 'settle for 2026-12-07: the port of the Gateway did not answer' in (
        first.output
    )
    assert 'log in before 2026-12-07 15:50:00 EST' in first.output
    assert 'done before 2026-12-07 16:00:00 EST' in first.output
    scene.control()
    settled = tick(scene, MONDAY, '15:55')

    assert settled.status == 0, settled.output
    assert 'attempt 1 of 3' in settled.output
    assert batch_state(scene) is BatchState.CLOSED
    assert jobs(scene) == [('run', FRIDAY, True), ('settle', MONDAY, True)]


def test_the_last_try_for_a_dividend_waits_too(scene: Scene):
    """At 08:00 the port is closed; at 09:00 the third attempt is still there."""
    scene.control()
    dividend_scene(scene)
    for clock in ('16:12', '16:42'):
        assert tick(scene, EVALUATION, clock).status == 1
    dividend_scene(scene, confirmed=True)
    scene.control(gateway=REFUSED)
    before = attempts(scene)
    assert tick(scene, EVALUATION, '20:00').output == '', 'the retry is not due yet'

    assert 'waiting' in tick(scene, FILL, '08:00').output
    assert attempts(scene) == before, 'the dividend is still waited for'
    scene.control()
    ran = tick(scene, FILL, '09:00')

    assert ran.status == 0, ran.output
    assert 'attempt 3 of 3' in ran.output
    assert len(sent_orders(scene.sim)) == 1


def test_a_port_that_closes_after_the_look_uses_no_attempt(scene: Scene):
    """The look finds it open and the connection does not: nothing was begun."""
    scene.control(gateway=REFUSED, gateway_first=[''])

    ran = tick(scene, FRIDAY, '16:12')

    assert ran.status == 0
    assert 'waiting: 2026-12-04 16:12:00 EST: run for 2026-12-04' in ran.last_line
    assert attempts(scene) == {}
    assert jobs(scene) == []
    scene.control()
    assert 'attempt 1 of 3' in tick(scene, FRIDAY, '16:17').output
    assert len(sent_orders(scene.sim)) == 1


def last_retry(scene: Scene) -> dict[str, dict[str, object]]:
    """Use two attempts on a dividend Yahoo lacks, confirm it, and return the record."""
    scene.control()
    dividend_scene(scene)
    for moment in ('16:12', '16:42'):
        assert tick(scene, EVALUATION, moment).status == 1
    dividend_scene(scene, confirmed=True)
    return attempts(scene)


def test_a_refused_connection_is_known_by_itself(scene: Scene):
    """The port is open before the connection and after it, and was not for it.

    The last attempt is not used up, and the next tick sends the order.
    """
    before = last_retry(scene)
    scene.control(gateway_first=['', REFUSED, ''])

    ran = tick(scene, FILL, '08:00')

    assert ran.status == 0, ran.output
    assert 'the port of the Gateway refused the connection; no attempt is used' in (
        ran.output
    )
    assert attempts(scene) == before
    scene.control()
    again = tick(scene, FILL, '08:05')
    assert 'attempt 3 of 3' in again.output
    assert len(sent_orders(scene.sim)) == 1


@pytest.mark.parametrize('failure', ['connect', 'account', 'account_summary'])
def test_a_failure_past_the_port_counts_whatever_the_port_does_next(
    scene: Scene, failure: str
):
    """IB was reached: the reason stays in the log, and the attempt stays used."""
    last_retry(scene)
    scene.control(gateway=REFUSED, gateway_first=['', ''])
    state = scene.ib
    if failure == 'account':
        state.managed_accounts = ['DU0000002']
    else:
        state.failing.add(failure)
    scene.change_ib(state)

    ran = tick(scene, FILL, '08:00')

    assert ran.status == 1
    said = 'not exactly the configured one' if failure == 'account' else 'in time'
    assert said in ran.last_line
    assert attempts(scene)['run']['count'] == 3
    assert jobs(scene)[-1] == ('run', EVALUATION, False)
    assert waits(scene) == []


@pytest.mark.parametrize(
    ('login', 'ticks', 'sent'),
    [
        ('09:17:29', ('09:17:30', '09:22:30'), 1),
        ('09:17:29', ('09:17:25', '09:22:25'), 1),
        ('09:26', ('09:25', '09:30'), 0),
    ],
)
def test_a_login_in_time_is_one_the_next_tick_can_use(
    scene: Scene, login: str, ticks: tuple[str, ...], sent: int
):
    """The time the log gives leaves a whole tick; a later login may miss them all."""
    assert (
        'log in before 2026-12-07 09:17:30 EST' in tick(scene, FRIDAY, '16:12').output
    )
    for moment in ticks:
        scene.control(gateway=REFUSED if moment < login else '')
        tick(scene, MONDAY, moment)

    assert len(sent_orders(scene.sim)) == sent
    assert waits(scene)[0][3] is (sent == 0)


def test_near_the_end_the_connection_itself_is_the_look(scene: Scene):
    """Another look would cost the last seconds; a refusal still uses no attempt."""
    scene.control(gateway_first=[''], gateway=REFUSED)

    ran = tick(scene, MONDAY, '09:27:29')

    # The only connection was the run's own: a look before it would have
    # taken the one answer that lets it through.
    assert ran.status == 0, ran.output
    assert len(sent_orders(scene.sim)) == 1


def test_a_refusal_near_the_end_is_a_wait_and_then_a_miss(scene: Scene):
    """The advice says that it may be too late, and no attempt is used."""
    first = tick(scene, MONDAY, '09:20')
    assert 'a login may come too late by now' in first.last_line
    assert attempts(scene) == {}

    ran = tick(scene, MONDAY, '09:28')

    assert ran.output.startswith('missed: run for 2026-12-04')
    assert waits(scene) == [('run for 2026-12-04', '12-07 09:20', '12-07 09:28', True)]


@pytest.mark.parametrize('answer', [REFUSED, ''])
def test_time_that_passes_in_the_look_is_noticed(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, answer: str
):
    """The Mac sleeps in the look and wakes after the cutoff."""
    scene.control()
    after = eastern(MONDAY, '09:28:03')

    def look(_broker: object) -> str:
        scene.set_clock(after)
        return answer

    monkeypatch.setattr(command.EndingBroker, 'closed_port', look)
    scene.set_clock(eastern(FRIDAY, '16:12'))

    ran = run_with(scene, {})

    assert 'attempt 1 of 3' not in ran.output
    assert sent_orders(scene.sim) == []
    if not answer:
        assert (ran.status, waits(scene)) == (0, [])
        return
    assert ran.status == 1
    assert ran.output.startswith('missed: run for 2026-12-04')
    assert waits(scene) == [('run for 2026-12-04', '12-04 16:12', '12-07 09:28', True)]
    path = waits_path(scene.folder / 'state' / 'ledger.sqlite', ACCOUNT)
    assert '65 h 16 min in all' in summary(read_waits(path), after)[0]


def test_a_miss_before_there_is_a_ledger_is_written_later(scene: Scene):
    """The next job makes the ledger, and the same tick adds the miss."""
    tick(scene, FRIDAY, '16:12')
    tick(scene, MONDAY, '09:30')
    path = waits_path(scene.folder / 'state' / 'ledger.sqlite', ACCOUNT)
    now = eastern(MONDAY, '09:35')
    assert '1 of them not in the ledger yet' in summary(read_waits(path), now)[0]
    assert tick(scene, MONDAY, '09:35').output == '', 'said once'
    scene.control()

    assert tick(scene, MONDAY, '09:41').status == 0

    assert sorted(jobs(scene)) == [('run', FRIDAY, False), ('settle', MONDAY, True)]
    assert 'not in the ledger' not in summary(read_waits(path), now)[0]
    before = contents(scene.folder / 'state' / 'ledger.sqlite')
    assert tick(scene, MONDAY, '09:46').output == ''
    assert contents(scene.folder / 'state' / 'ledger.sqlite') == before


def test_a_miss_waits_for_the_lock_that_an_upgrade_needs(scene: Scene):
    """A version 1 ledger is left alone while another command has the account."""
    path = scene.folder / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as database:
        database.executescript(ORIGINAL_SCHEMA)
        database.execute('PRAGMA user_version = 1')
    text = scene.config.read_text()
    scene.config.write_text(text + 'activity_query_id = "7"\n')
    tick(scene, FRIDAY, '16:12')
    config = load_config(scene.config)
    with RunLock.acquire(lock_path(config.paths.locks, config.account)):
        busy = tick(scene, MONDAY, '09:30')
        assert 'job outcome unavailable' in busy.output
        assert tick(scene, MONDAY, '09:31').output == '', 'said once'
        with closing(scene.ledger()) as ledger:
            assert ledger.version() == 1
    assert not list(path.parent.glob('*.bak'))

    tick(scene, MONDAY, '09:35')

    assert jobs(scene) == [('run', FRIDAY, False)]
    with closing(scene.ledger()) as ledger:
        assert ledger.version() == 6
        (job,) = ledger.paper_jobs(ACCOUNT)
    assert job.config_hash == config.trading_hash
    assert len(list(path.parent.glob('*.bak'))) == 1


def test_a_gateway_that_answers_the_port_and_not_the_api_is_a_failure(scene: Scene):
    """Logged in but cut off from IB: that uses attempts, as it did."""
    scene.control()
    state = scene.ib
    state.failing |= {'connect'}
    scene.change_ib(state)

    for clock in ('16:12', '16:42', '17:12'):
        assert tick(scene, FRIDAY, clock).status == 1

    assert attempts(scene)['run']['count'] == 3
    assert waits(scene) == []


def test_waiting_takes_no_lock_of_the_account(scene: Scene):
    """Another command holds the account; the tick looks at the port and leaves."""
    scene.control()
    scene.set_clock(eastern(FRIDAY, '16:12'))
    pending = scene.start_until_asked('run')
    scene.control(gateway=REFUSED)
    try:
        ran = scene.run('scheduled')
    finally:
        scene.control()
        scene.answer(pending, 'no\n')

    assert (ran.status, ran.output[:8]) == (0, 'waiting:')
    assert attempts(scene) == {}


GOOD: dict[str, object] = {
    'job': 'run',
    'day': '2026-12-04',
    'since': '2026-12-04T21:12:00+00:00',
    'seen': '2026-12-04T21:12:00+00:00',
    'login_by': '2026-12-07T14:17:30+00:00',
    'latest': '2026-12-07T14:28:00+00:00',
    'reason': REFUSED,
    'settings': 'f' * 64,
    'until': None,
    'missed': False,
    'recorded': False,
}
FIRST_MOMENT = '0001-01-01T00:00:00+00:00'


@pytest.mark.parametrize(
    'text',
    [
        'not json',
        '{}',
        '[1]',
        '[{"job": "run"}]',
        '[' * 400_000 + ']' * 400_000,
        f'[{" " * MAX_BYTES}]',
        *(
            json.dumps([GOOD | damage])
            for damage in (
                {'latest': FIRST_MOMENT},
                {'login_by': FIRST_MOMENT},
                {'since': '2026-12-05T21:12:00+00:00'},
                {'seen': '2026-12-08T21:12:00+00:00'},
                {'until': '2026-12-08T21:12:00+00:00'},
                {'seen': '2026-12-04T21:12:00'},
                {'missed': True},
                {'recorded': True},
                {'reason': 'refused\nsent: batch'},
                {'job': 'kill'},
            )
        ),
    ],
)
def test_a_damaged_record_of_waits_holds_nothing_back(scene: Scene, text: str):
    """It is evidence: it is left for somebody to look at, and the run goes on."""
    path = waits_path(scene.folder / 'state' / 'ledger.sqlite', ACCOUNT)
    path.parent.mkdir()
    path.write_text(text)
    waited = tick(scene, FRIDAY, '16:12')
    assert waited.status == 0
    assert 'the record of waits for the Gateway cannot be read' in waited.output
    assert attempts(scene) == {}
    scene.control()

    ran = tick(scene, FRIDAY, '16:17')

    assert ran.status == 0, ran.output
    assert len(sent_orders(scene.sim)) == 1
    assert path.read_text() == text
    assert 'cannot be read' in scene.run('status').output


@pytest.mark.parametrize('kind', ['pipe', 'link', 'folder'])
def test_a_record_that_is_no_file_holds_nothing_back(scene: Scene, kind: str):
    """Nobody writes to the pipe; opening it must not wait, and a link is not read."""
    path = waits_path(scene.folder / 'state' / 'ledger.sqlite', ACCOUNT)
    path.parent.mkdir()
    if kind == 'pipe':
        os.mkfifo(path, mode=0o600)
    elif kind == 'folder':
        path.mkdir()
    else:
        (scene.folder / 'elsewhere').write_text('[]')
        path.symlink_to(scene.folder / 'elsewhere')
    scene.control()

    ran = tick(scene, FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    assert 'cannot be read' in ran.output
    assert len(sent_orders(scene.sim)) == 1


def outage(months: Months, day: date, clocks: tuple[tuple[date, str], ...]) -> None:
    """Close the port from an evening's first tick to the last of `clocks`."""
    normal = months.tick

    def tick(at: datetime) -> Ran:
        if at.astimezone(paper.REPORT_ZONE).date() != day or at.hour < 18:
            return normal(at)
        scene = months.rotation.scene
        scene.control(gateway=REFUSED)
        ran = normal(at)
        for later, clock in clocks[:-1]:
            ran = normal(eastern(later, clock))
        scene.control()
        return normal(eastern(*clocks[-1])) if clocks else ran

    months.tick = tick


def test_a_rotation_goes_on_after_a_night_without_the_gateway(tmp_path: Path):
    """SGOV was sold on Monday; the port opens on Tuesday morning before the cutoff.

    The evening is one of the four weeks that the third check looks at.
    """
    months = Months(Rotation(tmp_path), FLIPS)
    monday, tuesday = date(2026, 11, 30), date(2026, 12, 1)
    outage(months, monday, ((monday, '22:00'), (tuesday, '09:10')))

    months.live()

    lines = months.readiness()
    assert months.sent()[4:] == [('sell', SGOV), ('buy', SPY)]
    assert [verdict(lines, number) for number in (1, 3, 4)] == ['PASS'] * 3, lines
    assert 'max 0.0000%' in next(line for line in lines if line[0] == '4')
    assert [line for line in lines if 'Gateway' in line] == [
        (
            'Gateway waits: 1 (0 under way, 0 missed), 16 h 58 min in all, longest '
            '16 h 58 min: run for 2026-11-30, 2026-11-30 16:12:00 EST to '
            '2026-12-01 09:10:00 EST'
        )
    ]


def test_a_missed_evening_of_a_rotation_fails_the_four_weeks(tmp_path: Path):
    """The port stays closed until after the cutoff, and the report names the miss."""
    months = Months(Rotation(tmp_path), FLIPS)
    monday, tuesday = date(2026, 11, 30), date(2026, 12, 1)
    outage(months, monday, ((monday, '22:00'), (tuesday, '09:29')))

    months.live()

    lines = months.readiness()
    third = next(line for line in lines if line[0] == '3')
    assert verdict(lines, 3) == 'FAIL', lines
    assert '1 failed, 0 unknown, first gap 2026-11-30 run' in third
    (total, miss) = [line for line in lines if 'Gateway' in line]
    assert '(0 under way, 1 missed)' in total
    assert miss == (
        'missed: run for 2026-11-30: the port of the Gateway refused the connection '
        'at every look from 2026-11-30 16:12:00 EST to 2026-11-30 22:00:00 EST; the '
        'job had to be done before 2026-12-01 09:28:00 EST'
    )


def test_a_miss_the_ledger_did_not_take_still_fails_the_four_weeks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The ledger was busy at the first try; the next tick writes the miss."""
    months = Months(Rotation(tmp_path), FLIPS)
    monday, tuesday = date(2026, 11, 30), date(2026, 12, 1)
    outage(months, monday, ((monday, '22:00'), (tuesday, '09:29')))
    write = Ledger.record_paper_job
    refused = 0

    def busy(ledger: Ledger, account: str, job: PaperJob, **named: Any) -> None:
        nonlocal refused
        if job.day == monday and job.job == 'run' and not refused:
            refused += 1
            message = 'database is locked'
            raise sqlite3.OperationalError(message)
        write(ledger, account, job, **named)

    monkeypatch.setattr(Ledger, 'record_paper_job', busy)

    months.live()

    assert refused == 1
    lines = months.readiness()
    assert verdict(lines, 3) == 'FAIL', lines
    assert '1 failed, 0 unknown, first gap 2026-11-30 run' in next(
        line for line in lines if line[0] == '3'
    )


def dates(scene: Scene) -> list[tuple[str, str, bool]]:
    """Return the scheduled jobs on record, as short text."""
    return [(job, f'{day:%m-%d}', succeeded) for job, day, succeeded in jobs(scene)]


SCHEDULE = [
    ('run', '10-30', True),
    ('settle', '11-02', True),
    ('run', '11-02', False),
    ('settle', '11-03', True),
    ('run', '11-03', False),
    ('settle', '11-04', True),
    ('run', '11-04', False),
    ('settle', '11-05', True),
    ('run', '11-05', False),
    ('settle', '11-06', True),
    ('run', '11-06', True),
    ('settle', '11-09', True),
    ('run', '11-09', True),
    ('settle', '11-10', True),
    ('run', '11-10', False),
    ('settle', '11-11', True),
    ('run', '11-11', False),
    ('settle', '11-12', True),
    ('run', '11-12', False),
    ('settle', '11-13', True),
    ('run', '11-13', True),
    ('settle', '11-16', True),
    ('run', '11-16', True),
    ('settle', '11-17', True),
    ('run', '11-17', False),
    ('settle', '11-18', True),
    ('run', '11-18', False),
]
"""Every job of the two rotations. An evening on which no batch was due is no evaluation."""


def contents(path: Path) -> list[str]:
    """Return a ledger as the statements that would make it again."""
    with closing(sqlite3.connect(path)) as database:
        return list(database.iterdump())


def test_a_rotation_in_separate_processes_leaves_the_same_ledger(tmp_path: Path):
    """What one tick keeps in memory is gone for the next, as under launchd.

    Out of SPY and back into it, with a night without the Gateway in each.
    The same weeks in one process must come to the same orders and records.
    """
    moves = weeks('up', 'down', 'up', 'up', 'up', 'up', 'up', 'up')
    until = date(2026, 11, 18)
    results: list[
        tuple[list[tuple[str, int]], list[str], dict[str, object], list[Wait]]
    ] = []
    for name in ('together', 'apart'):
        folder = tmp_path / name
        folder.mkdir()
        rotation = Rotation(folder)
        rotation.configure('window = 5', 'window = 2')
        months = Months(rotation, moves)
        if name == 'apart':

            def apart(at: datetime, scene: Scene = rotation.scene) -> Ran:
                scene.set_clock(at)
                return scene.run('scheduled')

            months.tick = apart
        for sold in (date(2026, 11, 9), date(2026, 11, 16)):
            outage(
                months,
                sold,
                ((sold, '20:00'), (sold + timedelta(days=1), '07:00')),
            )

        months.live(until=until)

        state = rotation.scene.folder / 'state'
        results.append(
            (
                months.sent(),
                contents(state / 'ledger.sqlite'),
                json.loads(attempts_file(rotation.scene).read_text()),
                read_waits(waits_path(state / 'ledger.sqlite', ACCOUNT)),
            )
        )
        # Asserted for each: a row that is lost in both would compare as equal.
        assert dates(rotation.scene) == SCHEDULE, name
        assert [
            (wait.name, clock(wait.since), clock(wait.seen), clock(wait.latest))
            for wait in read_waits(waits_path(state / 'ledger.sqlite', ACCOUNT))
        ] == [
            ('run for 2026-11-09', '11-09 16:12', '11-09 20:00', '11-10 09:28'),
            ('run for 2026-11-16', '11-16 16:12', '11-16 20:00', '11-17 09:28'),
        ]
    together, apart_ = results
    assert apart_[0] == [
        ('buy', SPY),
        ('buy', SGOV),
        ('sell', SPY),
        ('buy', SGOV),
        ('sell', SGOV),
        ('buy', SPY),
    ]
    assert {wait.reason for wait in apart_[3]} == {REFUSED}
    assert apart_ == together
