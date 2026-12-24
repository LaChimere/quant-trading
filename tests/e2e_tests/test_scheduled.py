"""Ticks of the schedule as processes against the simulated IB (design section 4.7).

A tick is `scheduled`: it starts `run` or `settle` when one is due, approves
a paper batch of the rule by itself and asks nothing. The week: evaluation on
Friday 2026-12-04, fill on Monday 2026-12-07.
"""

import dataclasses
import json
import os
import plistlib
import shutil
import subprocess
from collections import Counter
from datetime import UTC, date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run import cli, scheduled
from quant_trading.run.config import Config, Mode
from quant_trading.run.lock import RunLock
from quant_trading.run.rebalance import Ending
from tests.e2e_tests import command
from tests.e2e_tests.scenario import (
    ACCOUNT,
    QQQ,
    ROOT,
    SECOND_INSTRUMENT,
    SPY,
    Ran,
    Scene,
    eastern,
    rising,
)
from tests.e2e_tests.sim import CRASH_STATUS, YAHOO, run_auction, sent_orders
from tests.e2e_tests.test_rebalance import OPEN, SHARES, batch_state, order_state
from tests.e2e_tests.test_reserve import run_with

FRIDAY, SATURDAY, MONDAY = date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 7)
BATCH = 'qt-paper-20261204-1'
ORDER = f'{BATCH}-1'
BASELINE_READS = {
    'connect': 1,
    'account_summary': 4,
    'open_orders': 3,
    'completed_orders': 1,
    'executions': 1,
    'positions': 3,
    'daily_bars': 2,
    'trading_hours': 1,
}
"""What a tick that sends reads from IB, at commit 51b51b8."""


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene after a rising week, at the Friday's close plus twelve minutes."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(FRIDAY, '16:12'))
    return scene


def attempts_file(scene: Scene) -> Path:
    """Return where the attempts file of the scene's account is, beside the ledger."""
    return scheduled.attempts_path(scene.folder / 'state' / 'ledger.sqlite', ACCOUNT)


def attempts(scene: Scene) -> dict[str, dict[str, object]]:
    """Return the attempts file of the scene's account."""
    path = attempts_file(scene)
    return json.loads(path.read_text(encoding='utf-8'))


def test_a_week_runs_settles_and_closes_without_the_owner(scene: Scene):
    """The run sends after the close, the next tick starts nothing, settle closes the batch."""
    ran = scene.run('scheduled')
    assert ran.status == 0, ran.output
    lines = ran.output.strip().splitlines()
    assert lines[0] == (
        f'scheduled: 2026-12-04 16:12:00 EST: run for {FRIDAY}, attempt 1 of 3'
    )
    assert f'approved {BATCH} by the schedule, unattended' in ran.output
    assert 'Type' not in ran.output
    assert ran.last_line == f'sent: batch {BATCH}, 1 orders acknowledged'
    assert 'by the schedule, unattended, on the paper account' in scene.report(BATCH)
    assert order_state(scene) == (OrderState.SUBMITTED, 0)

    scene.set_clock(eastern(SATURDAY, '12:00'))
    again = scene.run('scheduled')
    assert (again.status, again.output) == (0, '')
    assert attempts(scene)['run']['done'] is True

    scene.set_clock(eastern(MONDAY, '09:35'))
    assert scene.run('scheduled').output == ''
    run_auction(scene.sim, at=eastern(MONDAY, '09:30'), price=OPEN)
    scene.set_clock(eastern(MONDAY, '09:41'))
    settled = scene.run('scheduled')
    assert settled.status == 0, settled.output
    assert f'settle for {MONDAY}' in settled.output
    assert f'closed batch {BATCH}' in settled.output
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.CLOSED
    assert len(sent_orders(scene.sim)) == 1
    scene.check_rules()


def test_a_failed_run_is_tried_again_after_the_gap_and_given_up_after_three(
    scene: Scene,
):
    """A node that does not start fails each attempt; a fourth is never made."""
    scene.control(start_fails=True)
    first = scene.run('scheduled')
    assert first.status == 1
    assert 'attempt 1 of 3' in first.output

    scene.set_clock(eastern(FRIDAY, '16:30'))
    assert scene.run('scheduled').output == ''

    for attempt, clock in ((2, '16:42'), (3, '17:12')):
        scene.set_clock(eastern(FRIDAY, clock))
        ran = scene.run('scheduled')
        assert ran.status == 1
        assert f'attempt {attempt} of 3' in ran.output

    scene.set_clock(eastern(FRIDAY, '18:00'))
    assert scene.run('scheduled').output == ''
    assert attempts(scene)['run']['count'] == 3
    assert sent_orders(scene.sim) == []


def test_a_retry_after_a_failure_sends_a_new_batch(scene: Scene):
    """The stopped batch stays stopped; the second attempt prepares and sends another."""
    scene.control(start_fails=True)
    assert scene.run('scheduled').status == 1
    scene.control()
    scene.set_clock(eastern(FRIDAY, '16:12') + timedelta(minutes=30))

    ran = scene.run('scheduled')

    assert ran.status == 0, ran.output
    second = 'qt-paper-20261204-2'
    assert batch_state(scene) is BatchState.STOPPED
    assert batch_state(scene, second) is BatchState.SENT
    assert [line['ref'] for line in sent_orders(scene.sim)] == [f'{second}-1']


def test_nothing_is_due_before_the_close_has_settled(scene: Scene):
    """Eleven minutes after the close the run is not due yet."""
    scene.set_clock(eastern(FRIDAY, '16:11'))
    ran = scene.run('scheduled')
    assert (ran.status, ran.output) == (0, '')
    assert not (scene.folder / 'state' / 'ledger.sqlite').exists()


def test_a_live_configuration_is_never_scheduled(scene: Scene):
    """The owner runs a live account: the tick refuses it before reading the clock."""
    text = scene.config.read_text(encoding='utf-8')
    scene.config.write_text(text.replace('mode = "paper"', 'mode = "live"'))

    ran = scene.run('scheduled')

    assert ran.status == 2
    assert ran.last_line == (
        'usage: only a paper account is scheduled; the owner runs a live one'
    )
    assert not (scene.folder / 'state').exists()


def test_a_broken_attempts_file_stops_the_tick(scene: Scene):
    """A file it cannot read is not taken as empty: that could start a job twice."""
    attempts_file(scene).parent.mkdir()
    attempts_file(scene).write_text('not json')

    ran = scene.run('scheduled')

    assert ran.status == 1
    assert 'the attempts file cannot be read' in ran.last_line
    assert sent_orders(scene.sim) == []


def tick(scene: Scene, capsys: pytest.CaptureFixture[str], *extra: str) -> Ran:
    """Run one tick in this process, so a test can replace a part of it."""
    status = command.run(
        [str(scene.sim), 'scheduled', '--config', str(scene.config), *extra]
    )
    return Ran(status, capsys.readouterr().out)


def test_a_tick_that_finds_another_running_starts_nothing(scene: Scene):
    """Two ticks at once, such as launchd's and one by hand: only one goes on."""
    locks = scene.folder / 'state' / 'locks'
    locks.mkdir(parents=True)
    held = RunLock.acquire(locks / f'{ACCOUNT}.scheduled.lock')
    try:
        ran = scene.run('scheduled')
    finally:
        held.release()

    assert (ran.status, ran.output) == (0, '')
    assert sent_orders(scene.sim) == []
    assert not attempts_file(scene).exists()


def test_the_retry_gap_counts_from_the_end_of_the_failed_attempt(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """An attempt that started at 16:12 and failed at 16:37 is retried from 17:07."""

    def slow_failure(*_arguments: object, **_keywords: object) -> Ending:
        scene.set_clock(eastern(FRIDAY, '16:37'))
        return Ending(1, 'stopped: invented for the test')

    monkeypatch.setattr(cli, '_locked', slow_failure)
    assert tick(scene, capsys).status == 1
    monkeypatch.undo()

    scene.set_clock(eastern(FRIDAY, '16:42'))
    assert tick(scene, capsys).output == ''
    scene.set_clock(eastern(FRIDAY, '17:07'))
    assert 'attempt 2 of 3' in tick(scene, capsys).output


def test_a_success_that_cannot_be_recorded_ends_with_status_1(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """Status 0 would hide that a later tick may start the job again."""
    writes: list[object] = []
    write = scheduled.write_attempts

    def second_write_fails(*arguments: Any) -> None:
        writes.append(arguments)
        if len(writes) > 1:
            raise PermissionError(13, 'Permission denied')
        write(*arguments)

    monkeypatch.setattr(scheduled, 'write_attempts', second_write_fails)
    ran = tick(scene, capsys)

    assert ran.status == 1
    assert ran.last_line.startswith(f'sent: batch {BATCH}, 1 orders acknowledged; ')
    assert 'the attempts file was not updated' in ran.last_line


def test_a_batch_the_owner_rejected_is_not_replaced_by_the_schedule(scene: Scene):
    """The owner said no for this evaluation day; the tick does not approve a second batch."""
    assert scene.run(answers='no\n').status == 1
    assert batch_state(scene) is BatchState.REJECTED

    ran = scene.run('scheduled')

    assert ran.status == 1
    assert f'the owner rejected batch {BATCH}' in ran.last_line
    assert sent_orders(scene.sim) == []


def test_a_question_of_the_data_checks_stops_the_tick_unrecorded(scene: Scene):
    """No answer is invented for the owner, and none is stored as theirs."""
    closes = rising(FRIDAY)
    adjusted = {
        day: close
        if day == FRIDAY
        else (close * Decimal('0.99')).quantize(Decimal('0.000001'))
        for day, close in closes.items()
    }
    scene.set_closes(closes, adjusted=adjusted, yahoo=False)

    ran = scene.run('scheduled')

    assert ran.status == 1
    assert 'a question of the data checks needs the owner' in ran.last_line
    ledger = scene.ledger()
    try:
        assert ledger.confirmations(ACCOUNT) == []
    finally:
        ledger.close()
    assert sent_orders(scene.sim) == []


_WHICH = shutil.which


def uv_at_homebrew(
    name: str, mode: int = os.F_OK | os.X_OK, path: str | None = None
) -> str | None:
    """Find uv where Homebrew puts it, and every other program as usual."""
    return '/opt/homebrew/bin/uv' if name == 'uv' else _WHICH(name, mode, path)


def test_launchd_prints_the_agent_and_makes_the_log_folder(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """The agent starts a tick from the repository's root with uv as the PATH has it."""
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(cli.shutil, 'which', uv_at_homebrew)

    ran = tick(scene, capsys, '--launchd')

    assert ran.status == 0
    plist = plistlib.loads(ran.output.encode())
    assert plist['ProgramArguments'][0] == '/opt/homebrew/bin/uv'
    assert plist['WorkingDirectory'] == str(ROOT)
    log = Path(plist['StandardOutPath'])
    assert log.name == 'scheduled.log'
    assert log.parent.is_dir()
    assert not log.exists()


def test_launchd_refuses_to_be_run_outside_the_repository_root(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """Started elsewhere, even in another project's root, it would miss the .env."""
    (scene.folder / 'pyproject.toml').touch()
    (scene.folder / '.git').mkdir()
    monkeypatch.chdir(scene.folder)
    monkeypatch.setattr(cli.shutil, 'which', uv_at_homebrew)

    ran = tick(scene, capsys, '--launchd')

    assert ran.status == 2
    assert 'root of the repository whose code it runs' in ran.last_line


def test_an_interrupted_attempt_counts_its_gap_from_the_interruption(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """A tick interrupted at 16:37 is not retried before 17:07.

    Only an interruption is recorded; after SIGTERM the gap counts from the start.
    """

    def interrupted(*_arguments: object, **_keywords: object) -> Ending:
        scene.set_clock(eastern(FRIDAY, '16:37'))
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, '_locked', interrupted)
    ran = tick(scene, capsys)
    assert ran.status == 1
    assert ran.last_line.startswith('stopped: interrupted; the attempt is recorded')
    monkeypatch.undo()

    scene.set_clock(eastern(FRIDAY, '16:42'))
    assert tick(scene, capsys).output == ''
    scene.set_clock(eastern(FRIDAY, '17:07'))
    assert 'attempt 2 of 3' in tick(scene, capsys).output


@pytest.mark.parametrize('ignored', ['', '*.scheduled.json*', '*.waits.json*'])
def test_the_tick_files_are_judged_only_for_the_tick(scene: Scene, ignored: str):
    """An ignore list that names the ledger alone still serves the other commands."""
    ignore = scene.folder / '.gitignore'
    subprocess.run(['git', 'init', '-q', str(scene.folder)], check=True)  # noqa: S603, S607 - git from the PATH, as the program uses it
    ignore.write_text(
        '/sim/\n/paper.toml\n/state/locks/\n/state/reports/\n/state/snapshots/\n'
        f'/state/ledger.sqlite\n/state/ledger.sqlite-journal\n{ignored}\n'
    )

    assert scene.run('settle').status == 0
    ran = scene.run('scheduled')
    assert ran.status == 2
    assert 'paths.ledger' in ran.last_line


@pytest.mark.parametrize(
    'name',
    [
        f'ledger.sqlite.{ACCOUNT}.waits.json',
        f'ledger.sqlite.{ACCOUNT}.scheduled.json',
        f'locks/{ACCOUNT}.scheduled.lock',
        f'locks/{ACCOUNT}.lock',
    ],
)
def test_a_file_git_tracks_already_is_refused_whatever_is_ignored(
    scene: Scene, name: str
):
    """The rules ignore the whole folder, but the index has the file with the id."""

    def git(*arguments: str) -> None:
        subprocess.run(['git', *arguments], cwd=scene.folder, check=True)  # noqa: S603, S607 - git from the PATH, as the program uses it

    git('init', '-q')
    (scene.folder / '.gitignore').write_text('/sim/\n/paper.toml\n/state/\n')
    path = scene.folder / 'state' / name
    path.parent.mkdir(parents=True)
    path.write_text('')
    git('add', '-f', '--', str(path))

    ran = scene.run('scheduled')

    assert ran.status == 2
    assert 'already tracks it' in ran.last_line
    assert ACCOUNT not in ran.output
    assert str(scene.folder) not in ran.output
    assert sent_orders(scene.sim) == []
    git('rm', '-q', '--cached', '--', str(path))
    path.unlink()
    assert scene.run('scheduled').status == 0


def test_an_unattended_live_batch_is_stopped_at_the_approval(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """The approval refuses a live batch on its own, whatever let it get that far."""
    paper_config = cli._paper_config

    def as_live(path: Path) -> Config:
        return dataclasses.replace(paper_config(path), mode=Mode.LIVE)

    monkeypatch.setattr(cli, '_paper_config', as_live)
    ran = tick(scene, capsys)

    assert ran.status == 1
    assert 'only a scheduled paper batch of the rule approves itself' in ran.last_line
    assert batch_state(scene) is BatchState.STOPPED
    assert sent_orders(scene.sim) == []


EVALUATION = date(2026, 12, 18)
FILL = date(2026, 12, 21)
DECEMBER_BATCH = 'qt-paper-20261218-1'


def dividend_scene(
    scene: Scene, *, confirmed: bool = False, evaluation: date = EVALUATION
) -> None:
    """Give SPY a synthetic one percent dividend step on the evaluation day."""
    state = scene.ib
    hours = state.hours[SPY]
    state.hours[SPY] = dataclasses.replace(
        hours,
        liquid_hours='20261221:0930-20261221:1600',
        trading_hours='20261221:0400-20261221:2000',
    )
    scene.change_ib(state)
    closes = rising(evaluation)
    adjusted = {
        day: close if day == evaluation else close * Decimal('0.99')
        for day, close in closes.items()
    }
    scene.set_closes(closes, adjusted=adjusted)
    if confirmed:
        path = scene.sim / YAHOO
        answer = json.loads(path.read_text())
        answer['SPY']['dividend_days'] = [evaluation.isoformat()]
        path.write_text(json.dumps(answer))


@pytest.fixture
def delayed(scene: Scene, capsys: pytest.CaptureFixture[str]) -> Scene:
    """Stop twice while the event is missing, each tick reading the attempts file."""
    dividend_scene(scene)
    for clock in ('16:12', '16:42'):
        scene.set_clock(eastern(EVALUATION, clock))
        ran = tick(scene, capsys)
        assert ran.status == 1, ran.output
        assert 'a data check failed' in ran.output
    return scene


def test_late_dividend_waits_for_monday_then_sends_once(delayed: Scene):
    """A restart over the weekend cannot use the last attempt early or twice."""
    dividend_scene(delayed, confirmed=True)
    for day, clock in ((EVALUATION, '17:12'), (FILL, '07:59')):
        delayed.set_clock(eastern(day, clock))
        assert delayed.run('scheduled').output == ''
    assert attempts(delayed)['run']['count'] == 2
    delayed.set_clock(eastern(FILL, '08:00'))
    ran = delayed.run('scheduled')
    assert ran.status == 0, ran.output
    assert 'attempt 3 of 3' in ran.output
    assert f'approved {DECEMBER_BATCH} by the schedule' in ran.output
    delayed.set_clock(eastern(FILL, '08:35'))
    assert delayed.run('scheduled').output == ''
    assert len(sent_orders(delayed.sim)) == 1
    delayed.check_rules(settled=False)


@pytest.mark.parametrize(
    'answer', ['missing', 'unavailable', 'incomplete', 'both_disappear', 'price']
)
def test_a_deferred_tick_needs_positive_confirmation_and_clean_checks(
    delayed: Scene, capsys: pytest.CaptureFixture[str], answer: str
):
    """A warning or the disappearance of both signals cannot establish recovery."""
    path = delayed.sim / YAHOO
    if answer == 'both_disappear':
        delayed.set_closes(rising(EVALUATION))
    elif answer == 'unavailable':
        path.unlink()
    elif answer in {'price', 'incomplete'}:
        dividend_scene(delayed, confirmed=True)
        data = json.loads(path.read_text())
        closes = data['SPY']['closes']
        if answer == 'price':
            closes[str(EVALUATION)] = '1'
        else:
            del closes[str(EVALUATION)]
        path.write_text(json.dumps(data))

    delayed.set_clock(eastern(FILL, '08:15'))
    ran = tick(delayed, capsys)
    assert ran.status == 1, ran.output
    assert 'No attempts remain' in ran.output
    assert attempts(delayed)['run']['count'] == 3
    dividend_scene(delayed, confirmed=True)
    delayed.set_clock(eastern(FILL, '09:00'))
    assert tick(delayed, capsys).output == ''
    assert sent_orders(delayed.sim) == []
    ledger = delayed.ledger()
    try:
        assert ledger.batches_on(ACCOUNT, EVALUATION) == []
        assert ledger.confirmations(ACCOUNT) == []
    finally:
        ledger.close()


@pytest.mark.parametrize('failure_time', ['16:12', '16:42'])
def test_a_report_write_error_cannot_erase_a_missing_dividend(
    scene: Scene, capsys: pytest.CaptureFixture[str], failure_time: str
):
    """A report already on disk makes exclusive creation fail on either check."""
    dividend_scene(scene)
    stamp = eastern(EVALUATION, failure_time).astimezone(UTC)
    report = scene.folder / 'state/reports' / f'run-{stamp:%Y%m%dT%H%M%SZ}.md'
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text('existing report')
    for clock in ('16:12', '16:42'):
        scene.set_clock(eastern(EVALUATION, clock))
        ran = tick(scene, capsys)
        assert ran.status == 1
        if clock == failure_time:
            assert 'FileExistsError' in ran.output
            assert 'Earliest retry' in ran.output
    assert report.read_text() == 'existing report'
    dividend_scene(scene, confirmed=True)
    scene.set_clock(eastern(EVALUATION, '17:12'))
    assert scene.run('scheduled').output == ''
    assert attempts(scene)['run']['count'] == 2
    assert sent_orders(scene.sim) == []
    scene.set_clock(eastern(FILL, '08:00'))
    assert 'attempt 3 of 3' in scene.run('scheduled').output
    assert len(sent_orders(scene.sim)) == 1


@pytest.mark.parametrize('failure', ['write', 'exit'])
def test_restart_without_the_second_result_waits_for_the_last_window(
    scene: Scene,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
):
    """Lose the ending after both checks fail, then restart with a usable event."""
    dividend_scene(scene)
    scene.set_clock(eastern(EVALUATION, '16:12'))
    assert tick(scene, capsys).status == 1
    scene.set_clock(eastern(EVALUATION, '16:42'))
    write = scheduled.write_attempts
    started = False

    def lose_ending(*arguments: Any) -> None:
        nonlocal started
        if started:
            if failure == 'exit':
                raise SystemExit(CRASH_STATUS)
            raise PermissionError(13, 'Permission denied')
        write(*arguments)
        started = True

    monkeypatch.setattr(scheduled, 'write_attempts', lose_ending)
    if failure == 'exit':
        with pytest.raises(SystemExit):
            tick(scene, capsys)
    else:
        ran = tick(scene, capsys)
        assert ran.status == 1
        assert 'a data check failed' in ran.output
        assert 'the attempts file was not updated' in ran.output
    assert attempts(scene)['run']['count'] == 2
    dividend_scene(scene, confirmed=True)
    scene.set_clock(eastern(EVALUATION, '17:12'))
    early = scene.run('scheduled')
    assert early.output == ''
    assert sent_orders(scene.sim) == []
    pending = attempts(scene)['run']['pending']
    assert isinstance(pending, dict)
    assert pending['deferred'] is None
    scene.set_clock(eastern(FILL, '08:00'))
    ran = scene.run('scheduled')
    assert ran.status == 0, ran.output
    assert 'attempt 3 of 3' in ran.output
    assert len(sent_orders(scene.sim)) == 1


def test_second_attempt_crash_after_handoff_cannot_send_again(
    scene: Scene, capsys: pytest.CaptureFixture[str]
):
    """A real process exits after the broker receives the order on attempt two."""
    dividend_scene(scene)
    scene.set_clock(eastern(EVALUATION, '16:12'))
    assert tick(scene, capsys).status == 1
    dividend_scene(scene, confirmed=True)
    scene.set_clock(eastern(EVALUATION, '16:42'))
    scene.control(answer='crash_after_sending')
    assert scene.run('scheduled').status == CRASH_STATUS
    scene.control()
    scene.set_clock(eastern(EVALUATION, '17:12'))
    assert scene.run('scheduled').output == ''
    scene.set_clock(eastern(FILL, '08:00'))
    assert 'attempt 3 of 3' in scene.run('scheduled').output
    assert len(sent_orders(scene.sim)) == 1


@pytest.mark.parametrize('second', ['QQQ', 'both'])
def test_multiple_missing_contracts_keep_the_gap_and_require_both_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], second: str
):
    """Neither a change of contract nor two repeated events qualify."""
    scene = Scene(tmp_path, second_instrument=True)
    dividend_scene(scene)
    path = scene.sim / YAHOO
    data = json.loads(path.read_text())
    first = 'both' if second == 'both' else 'SPY'
    for clock, missing in (('16:12', first), ('16:42', second)):
        for symbol, answer in data.items():
            answer['dividend_days'] = (
                [] if missing in {symbol, 'both'} else [str(EVALUATION)]
            )
        path.write_text(json.dumps(data))
        scene.set_clock(eastern(EVALUATION, clock))
        assert tick(scene, capsys).status == 1
    pending = attempts(scene)['run']['pending']
    assert isinstance(pending, dict)
    assert pending['contracts'] == sorted(scene.instruments)
    scene.set_clock(eastern(EVALUATION, '17:12'))
    scene.set_closes(rising(EVALUATION))
    ran = tick(scene, capsys)
    assert 'attempt 3 of 3' in ran.output
    assert 'No attempts remain' in ran.output
    assert sent_orders(scene.sim) == []


def test_mixed_failure_on_the_second_attempt_keeps_the_normal_gap(
    scene: Scene, capsys: pytest.CaptureFixture[str]
):
    """A price discrepancy alongside the dividend disqualifies the second stop."""
    dividend_scene(scene)
    scene.set_clock(eastern(EVALUATION, '16:12'))
    assert tick(scene, capsys).status == 1
    path = scene.sim / YAHOO
    data = json.loads(path.read_text())
    data['SPY']['closes'][str(EVALUATION)] = '1'
    path.write_text(json.dumps(data))
    scene.set_clock(eastern(EVALUATION, '16:42'))
    assert tick(scene, capsys).status == 1

    pending = attempts(scene)['run']['pending']
    assert isinstance(pending, dict)
    assert pending['deferred'] is False

    dividend_scene(scene, confirmed=True)
    scene.set_clock(eastern(EVALUATION, '17:12'))
    assert 'attempt 3 of 3' in tick(scene, capsys).output
    assert len(sent_orders(scene.sim)) == 1


def test_late_second_attempt_and_report_use_the_later_of_both_limits(
    scene: Scene, capsys: pytest.CaptureFixture[str]
):
    """A sleeping machine first wakes for the retry at 07:50 Eastern."""
    dividend_scene(scene)
    scene.set_clock(eastern(EVALUATION, '16:12'))
    assert tick(scene, capsys).status == 1
    scene.set_clock(eastern(FILL, '07:50'))
    assert tick(scene, capsys).status == 1
    reports = sorted((scene.folder / 'state/reports').glob('run-*.md'))
    assert '2026-12-18 16:42:00 EST' in reports[0].read_text()
    assert '2026-12-21 08:20:00 EST' in reports[1].read_text()
    assert ACCOUNT not in reports[1].read_text()
    scene.set_clock(eastern(FILL, '08:19:59'))
    assert tick(scene, capsys).output == ''
    scene.set_clock(eastern(FILL, '08:20'))
    assert 'attempt 3 of 3' in tick(scene, capsys).output


def test_sleep_past_the_margin_expires_the_retry(
    delayed: Scene, capsys: pytest.CaptureFixture[str]
):
    """A late wake neither consumes the last run nor displaces settlement."""
    dividend_scene(delayed, confirmed=True)
    for clock in ('09:27:30', '09:28', '09:30'):
        delayed.set_clock(eastern(FILL, clock))
        assert tick(delayed, capsys).output == ''
    delayed.set_clock(eastern(FILL, '09:41'))
    assert 'settle for 2026-12-21' in tick(delayed, capsys).output
    assert attempts(delayed)['run']['count'] == 2
    assert sent_orders(delayed.sim) == []


@pytest.mark.parametrize('crash', [False, True])
def test_an_intervening_batch_cannot_be_replaced(
    delayed: Scene, capsys: pytest.CaptureFixture[str], *, crash: bool
):
    """Reconcile a planned order or respect a stopped batch left by an interactive run."""
    dividend_scene(delayed, confirmed=True)
    if crash:
        delayed.control(answer='crash_before_sending')
        assert delayed.approve(DECEMBER_BATCH).status == CRASH_STATUS
    else:
        delayed.control(start_fails=True)
        assert delayed.approve(DECEMBER_BATCH).status == 1
        assert batch_state(delayed, DECEMBER_BATCH) is BatchState.STOPPED
    delayed.control()
    delayed.set_clock(eastern(FILL, '08:00'))
    ran = tick(delayed, capsys)
    assert ran.status == 1
    assert ('submit_unknown' if crash else 'a batch already exists') in ran.output
    assert sent_orders(delayed.sim) == []


def test_concurrent_last_ticks_and_crash_after_handoff(delayed: Scene):
    """Only one process hands over an order and the crash consumes attempt three."""
    dividend_scene(delayed, confirmed=True)
    delayed.control(answer='crash_after_sending')
    delayed.set_clock(eastern(FILL, '08:00'))
    processes = [delayed.start('scheduled') for _ in range(2)]
    for process in processes:
        process.communicate(timeout=120)
    assert sorted(process.returncode for process in processes) == [0, CRASH_STATUS]
    assert attempts(delayed)['run']['count'] == 3
    delayed.control()
    delayed.set_clock(eastern(FILL, '08:31'))
    assert delayed.run('scheduled').output == ''
    assert len(sent_orders(delayed.sim)) == 1


@pytest.mark.parametrize(
    ('evaluation', 'first', 'fill'),
    [
        (date(2026, 10, 30), '16:12', date(2026, 11, 2)),
        (date(2026, 12, 24), '13:12', date(2026, 12, 28)),
    ],
)
def test_exchange_open_controls_the_retry_across_dst_and_christmas(
    scene: Scene,
    capsys: pytest.CaptureFixture[str],
    evaluation: date,
    first: str,
    fill: date,
):
    """Use the next exchange open after the clock change or early close and holiday."""
    dividend_scene(scene, evaluation=evaluation)
    start = eastern(evaluation, first)
    for minute in (0, 30):
        scene.set_clock(start + timedelta(minutes=minute))
        ran = tick(scene, capsys)
        assert ran.status == 1, ran.output
    assert f'{fill} 08:00:00 EST' in ran.output
    for moment in (start + timedelta(days=1), eastern(fill, '07:59:59')):
        scene.set_clock(moment)
        assert tick(scene, capsys).output == ''
    scene.set_clock(eastern(fill, '08:00'))
    assert 'attempt 3 of 3' in tick(scene, capsys).output


@pytest.mark.parametrize('count', [2, 3])
def test_old_attempts_keep_their_budget(
    scene: Scene, capsys: pytest.CaptureFixture[str], count: int
):
    """An old record has no evidence of a dividend failure, even on December 18.

    Earlier versions kept it with the locks; it is taken over from there.
    """
    locks = scene.folder / 'state/locks'
    locks.mkdir(parents=True)
    path = scheduled.former_attempts_path(locks, ACCOUNT)
    old: dict[str, object] = {
        'day': str(EVALUATION),
        'count': count,
        'last': eastern(EVALUATION, '16:42').isoformat(),
        'done': False,
    }
    path.write_text(json.dumps({'run': old}))
    dividend_scene(scene)
    scene.set_clock(eastern(EVALUATION, '17:12'))
    ran = tick(scene, capsys)
    if count == scheduled.MAX_ATTEMPTS:
        assert ran.output == ''
    else:
        assert 'attempt 3 of 3' in ran.output
    scene.set_clock(eastern(FILL, '08:00'))
    assert tick(scene, capsys).output == ''
    assert attempts(scene)['run']['count'] == 3
    assert sent_orders(scene.sim) == []


def test_pending_retry_cannot_move_to_another_fill_or_evaluation(
    delayed: Scene, capsys: pytest.CaptureFixture[str]
):
    """A changed fill suppresses the retry. A new evaluation has its own budget."""
    records = attempts(delayed)
    pending = records['run']['pending']
    assert isinstance(pending, dict)
    pending['fill'] = '2026-12-22'
    path = attempts_file(delayed)
    path.write_text(json.dumps(records))
    delayed.set_clock(eastern(FILL, '08:00'))
    assert tick(delayed, capsys).output == ''
    assert attempts(delayed) == records

    next_evaluation = date(2026, 12, 24)
    delayed.set_clock(eastern(next_evaluation, '13:12'))
    dividend_scene(delayed, evaluation=next_evaluation)
    ran = tick(delayed, capsys)
    assert 'run for 2026-12-24, attempt 1 of 3' in ran.output
    assert sent_orders(delayed.sim) == []


def test_an_instrument_that_was_taken_out_is_still_waited_for(tmp_path: Path):
    """Its dividend stopped the first attempt; removing it does not settle that."""
    scene = Scene(tmp_path, second_instrument=True)
    scene.set_clock(eastern(FRIDAY, '16:12'))
    scene.set_closes(rising(FRIDAY))
    state = scene.ib
    state.bars[QQQ, Series.ADJUSTED_LAST] = [
        Bar(bar.day, price, price, price, price)
        for bar in state.bars[QQQ, Series.ADJUSTED_LAST]
        for price in (bar.close * Decimal('0.99') if bar.day < FRIDAY else bar.close,)
    ]
    scene.change_ib(state)
    assert scene.run('scheduled').status == 1
    text = scene.config.read_text(encoding='utf-8')
    scene.config.write_text(text.replace(SECOND_INSTRUMENT, ''), encoding='utf-8')
    scene.set_clock(eastern(FRIDAY, '16:42'))

    ran = scene.run('scheduled')

    assert ran.status == 1
    assert 'a data check failed' in ran.last_line
    assert sent_orders(scene.sim) == []


def test_the_rule_without_a_reserve_reads_ib_no_more_often_than_it_did(scene: Scene):
    """A read more is a read that can fail; the counts are those of 2026-12-22."""
    seen: Counter[str] = Counter()

    ran = run_with(scene, {}, seen=seen)

    assert ran.last_line == f'sent: batch {BATCH}, 1 orders acknowledged'
    assert seen == BASELINE_READS


def test_settling_without_a_reserve_asks_nothing_of_the_calendar(scene: Scene):
    """A lead no run could use never kept `settle` from working, and still does not."""
    assert scene.run('scheduled').status == 0
    text = scene.config.read_text(encoding='utf-8')
    scene.config.write_text(
        text.replace('cutoff_lead_seconds = 120', 'cutoff_lead_seconds = 86400'),
        encoding='utf-8',
    )
    run_auction(scene.sim, at=eastern(MONDAY, '09:30'), price=OPEN)
    scene.set_clock(eastern(MONDAY, '09:41'))

    assert scene.run('settle').last_line == 'settled: nothing is left open'
