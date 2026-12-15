"""Ticks of the schedule as processes against the simulated IB (design section 4.7).

A tick is `scheduled`: it starts `run` or `settle` when one is due, approves
a paper batch of the rule by itself and asks nothing. The week: evaluation on
Friday 2026-12-04, fill on Monday 2026-12-07.
"""

import json
from datetime import date, timedelta
from typing import TYPE_CHECKING

import pytest

from quant_trading.orders.states import BatchState, OrderState
from tests.e2e_tests.scenario import ACCOUNT, Scene, eastern, rising
from tests.e2e_tests.sim import run_auction, sent_orders
from tests.e2e_tests.test_rebalance import OPEN, SHARES, batch_state, order_state

if TYPE_CHECKING:
    from pathlib import Path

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
