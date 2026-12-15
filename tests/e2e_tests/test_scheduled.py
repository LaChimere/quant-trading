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
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run import cli, scheduled
from quant_trading.run.config import Config, Mode
from quant_trading.run.lock import RunLock
from quant_trading.run.rebalance import Ending
from tests.e2e_tests import command
from tests.e2e_tests.scenario import ACCOUNT, ROOT, Ran, Scene, eastern, rising
from tests.e2e_tests.sim import run_auction, sent_orders
from tests.e2e_tests.test_rebalance import OPEN, SHARES, batch_state, order_state

FRIDAY, SATURDAY, MONDAY = date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 7)
BATCH = 'qt-paper-20261204-1'
ORDER = f'{BATCH}-1'


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene after a rising week, at the Friday's close plus twelve minutes."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(FRIDAY, '16:12'))
    return scene


def attempts(scene: Scene) -> dict[str, dict[str, object]]:
    """Return the attempts file of the scene's account."""
    path = scene.folder / 'state' / 'locks' / f'{ACCOUNT}.scheduled.json'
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
    locks = scene.folder / 'state' / 'locks'
    locks.mkdir(parents=True)
    (locks / f'{ACCOUNT}.scheduled.json').write_text('not json')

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
    assert not (locks / f'{ACCOUNT}.scheduled.json').exists()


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


def test_the_tick_files_are_judged_only_for_the_tick(scene: Scene):
    """A locks folder that ignores only lock files still serves the other commands."""
    ignore = scene.folder / '.gitignore'
    subprocess.run(['git', 'init', '-q', str(scene.folder)], check=True)  # noqa: S603, S607 - git from the PATH, as the program uses it
    ignore.write_text(
        '/sim/\n/paper.toml\n/state/*\n!/state/locks/\n/state/locks/*.lock\n'
    )

    assert scene.run('settle').status == 0
    ran = scene.run('scheduled')
    assert ran.status == 2
    assert 'paths.locks' in ran.last_line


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
