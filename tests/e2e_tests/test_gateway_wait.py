"""Ticks while IB Gateway's port is closed, and after it (design section 4.7).

A Gateway that asks for a login has closed its port. The jobs of the
schedule then wait without using an attempt, until their last moment. The
tests of a single job start each tick as a process of its own.
"""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
lazy from pathlib import Path

import pytest

from quant_trading.orders.states import BatchState
from quant_trading.run import paper
from quant_trading.run.waits import read_waits, waits_path
from tests.e2e_tests.scenario import ACCOUNT, SPY, Ran, Scene, eastern, rising
from tests.e2e_tests.sim import run_auction, sent_orders
from tests.e2e_tests.test_paper_gate import FLIPS, Months, verdict, weeks
from tests.e2e_tests.test_rebalance import OPEN, batch_state
from tests.e2e_tests.test_reserve import SGOV, Rotation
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
        'Gateway refused the connection; it is looked at again on every tick before '
        '2026-12-07 09:28:00 EST, and no attempt is used'
    )
    for clock in ('16:17', '17:30', '23:55'):
        again = tick(scene, FRIDAY, clock)
        assert (again.status, again.output) == (0, ''), 'the log holds a wait once'
    assert attempts(scene) == {}
    shown = scene.run('status').output
    assert (
        'waiting for the Gateway: run for 2026-12-04, since 2026-12-04 16:12 EST: its '
        'port refused the connection; the job can start before 2026-12-07 09:28 EST'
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
    assert tick(scene, MONDAY, '09:27').output == ''

    ran = tick(scene, MONDAY, '09:30')

    assert ran.status == 1
    assert ran.output.splitlines()[0] == (
        'missed: run for 2026-12-04: the port of the Gateway refused the connection '
        'at every look from 2026-12-04 16:12:00 EST to 2026-12-07 09:27:00 EST; the '
        'job could start before 2026-12-07 09:28:00 EST'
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
    assert 'before 2026-12-07 16:00:00 EST' in first.output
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
    scene.control(gateway=REFUSED, gateway_after=1)

    ran = tick(scene, FRIDAY, '16:12')

    assert ran.status == 0
    assert 'waiting: 2026-12-04 16:12:00 EST: run for 2026-12-04' in ran.last_line
    assert attempts(scene) == {}
    assert jobs(scene) == []
    scene.control()
    assert 'attempt 1 of 3' in tick(scene, FRIDAY, '16:17').output
    assert len(sent_orders(scene.sim)) == 1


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


@pytest.mark.parametrize('text', ['not json', '{}', '[{"job": "run"}]', '[1]'])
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
        'job could start before 2026-12-01 09:28:00 EST'
    )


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
    results: list[tuple[object, ...]] = []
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
                waits(rotation.scene),
            )
        )
    together, apart_ = results
    assert apart_[0] == [
        ('buy', SPY),
        ('buy', SGOV),
        ('sell', SPY),
        ('buy', SGOV),
        ('sell', SGOV),
        ('buy', SPY),
    ]
    assert len(waits(rotation.scene)) == 2
    assert apart_ == together
