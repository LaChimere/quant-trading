"""The `resolve` command as a real process against the simulated IB (design section 4.1).

The owner records how an order ended when IB's records cannot settle it. The
week is the one of `test_rebalance`: evaluation on Friday 2026-12-04, the fill
on Monday 2026-12-07. All values are invented.
"""

import dataclasses
import signal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.broker.port import BrokerOrder
from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState, OrderState, Source
from tests.e2e_tests.scenario import ACCOUNT, SPY, Scene, eastern, rising
from tests.e2e_tests.sim import sent_orders
from tests.e2e_tests.test_rebalance import (
    BATCH,
    FRIDAY,
    MONDAY,
    NEXT_SATURDAY,
    ORDER,
    SATURDAY,
    SHARES,
    batch_state,
    open_market,
    order_state,
)

if TYPE_CHECKING:
    import subprocess
    from pathlib import Path

    from tests.e2e_tests.scenario import Ran

IMPOSSIBLE = (
    f'stopped: an order for {SHARES} is filled with all {SHARES} shares and '
    'cancelled or expired with fewer'
)
TOO_MANY = (
    f'stopped: the order is for {SHARES} and the ledger counts 0 filled, so it '
    f'cannot have filled {SHARES + 1}'
)
LISTED_SINCE = (
    f'stopped: order {ORDER} was left as it is, because since the question IB '
    'lists it as open'
)
BAD_EVIDENCE = 'stopped: the evidence must be 1 to 500 printable characters on one line'
EVIDENCE = 'activity statement of 2026-12-07, no trade under this reference'


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene on the Saturday after a rising week: the rule says buy."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    return scene


def resolve(
    scene: Scene,
    state: str = 'expired',
    filled: int = 0,
    *,
    order: str = ORDER,
    answer: str | None = None,
    evidence: str = EVIDENCE,
) -> Ran:
    """Run `resolve` for one order and type the answer, the order's id by default."""
    return scene.run(
        'resolve',
        '--order',
        order,
        '--state',
        state,
        '--filled',
        str(filled),
        '--evidence',
        evidence,
        answers=f'{order if answer is None else answer}\n',
    )


def never_sent(scene: Scene) -> None:
    """Leave an order planned by a run that ended before sending it."""
    scene.control(answer='crash_before_sending')
    scene.approve(BATCH)
    scene.control()


def lost_from_ib(scene: Scene) -> None:
    """Send an order, fill it, and let IB stop listing the order and its executions."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    state = scene.ib
    state.completed_orders, state.executions = [], []
    scene.change_ib(state)


def test_an_order_that_never_left_is_resolved_and_the_account_is_free(scene: Scene):
    """The dead end of a crash before sending: the owner records that nothing was sent."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    assert scene.run().status == 1

    ran = resolve(scene)

    assert (ran.status, ran.last_line) == (0, 'settled: nothing is left open')
    assert f'recorded: order {ORDER} is expired with 0 filled' in ran.output
    assert f'closed batch {BATCH}' in ran.output
    assert order_state(scene) == (OrderState.EXPIRED, 0)
    assert batch_state(scene) is BatchState.CLOSED
    ledger = scene.ledger()
    try:
        event = ledger.order_events(ORDER)[-1]
    finally:
        ledger.close()
    assert (event.source, event.state, event.note) == (
        Source.OWNER,
        OrderState.EXPIRED,
        EVIDENCE,
    )
    report = scene.report(BATCH)
    assert '## Owner resolution' in report
    assert f'- Evidence: {EVIDENCE}' in report
    scene.check_rules()


def test_a_fill_ib_no_longer_lists_is_recorded_and_reconciles(scene: Scene):
    """IB holds the shares and lists nothing; the owner records the fill."""
    lost_from_ib(scene)
    assert f'unfinished: {ORDER} is submit_unknown' in scene.run().output

    ran = resolve(scene, 'filled', SHARES)

    assert (ran.status, ran.last_line) == (0, 'settled: nothing is left open')
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.CLOSED
    scene.check_rules()


def test_an_order_recovery_sends_to_the_owner_is_resolved(scene: Scene):
    """IB's records contradict the order: an execution on the other side."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    state = scene.ib
    state.executions = [
        dataclasses.replace(execution, side=Side.SELL) for execution in state.executions
    ]
    scene.change_ib(state)
    blocked = scene.run()
    assert f'needs the owner: {ORDER}:' in blocked.output
    assert blocked.last_line == 'stopped: an order needs an owner resolution'

    ran = resolve(scene, 'filled', SHARES)

    assert (ran.status, ran.last_line) == (0, 'settled: nothing is left open')
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.CLOSED


def test_a_resolution_that_ib_positions_contradict_leaves_a_difference(scene: Scene):
    """The owner says nothing filled while IB holds the shares: reconciliation finds it."""
    lost_from_ib(scene)

    ran = resolve(scene)

    assert (ran.status, ran.last_line) == (
        1,
        'stopped: a reconciliation difference is open',
    )
    assert f'instrument {SPY}: the ledger holds 0 and IB holds {SHARES}' in ran.output
    assert order_state(scene) == (OrderState.EXPIRED, 0)
    assert batch_state(scene) is BatchState.SENT


def test_an_order_ib_can_settle_is_settled_by_ib(scene: Scene):
    """Recovery runs first; what the owner said is not needed and not recorded."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)

    ran = resolve(scene)

    assert (ran.status, ran.last_line) == (
        0,
        f'nothing to resolve: order {ORDER} is filled with {SHARES} filled',
    )
    assert order_state(scene) == (OrderState.FILLED, SHARES)


def test_an_order_that_may_still_fill_is_not_resolved(scene: Scene):
    """Before its time in force ends, and while IB lists it as open."""
    never_sent(scene)
    early = resolve(scene)
    assert early.status == 1
    assert 'because its time in force has not ended' in early.last_line
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)


def test_an_order_ib_lists_as_open_is_not_resolved(scene: Scene):
    """It rests at IB after its session too, here held back; the owner cancels it first."""
    assert scene.approve(BATCH).status == 0
    scene.set_clock(eastern(MONDAY, '12:00'))

    ran = resolve(scene)

    assert ran.status == 1
    assert 'because IB lists it as open' in ran.last_line
    assert order_state(scene) == (OrderState.SUBMITTED, 0)


@pytest.mark.parametrize(
    ('arguments', 'line'),
    [
        ({'answer': 'yes'}, f'stopped: order {ORDER} was left as it is'),
        ({'answer': ''}, f'stopped: order {ORDER} was left as it is'),
        (
            {'state': 'filled', 'filled': 3},
            IMPOSSIBLE,
        ),
        (
            {'state': 'cancelled', 'filled': SHARES},
            IMPOSSIBLE,
        ),
        (
            {'filled': SHARES + 1},
            TOO_MANY,
        ),
        ({'evidence': '   '}, BAD_EVIDENCE),
        ({'evidence': 'seen\n\n## Decision\n\n- approved'}, BAD_EVIDENCE),
        ({'evidence': 'seen \x1b[2J'}, BAD_EVIDENCE),
        ({'evidence': 'x' * 501}, BAD_EVIDENCE),
        (
            {'order': 'qt-paper-20261204-9-1'},
            'stopped: the ledger holds no order qt-paper-20261204-9-1 of this account',
        ),
    ],
)
def test_a_resolution_that_cannot_be_recorded_changes_nothing(
    scene: Scene, arguments: dict[str, Any], line: str
):
    """A wrong answer, an impossible outcome, no evidence and an unknown order."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    scene.run()
    before = order_state(scene)

    ran = resolve(scene, **arguments)

    assert (ran.status, ran.last_line) == (1, line)
    assert 'Traceback' not in ran.output
    assert order_state(scene) == before == (OrderState.SUBMIT_UNKNOWN, 0)


@pytest.mark.parametrize(
    'arguments',
    [
        ('--order', ORDER, '--state', 'expired', '--filled', '0'),
        ('--order', ORDER, '--state', 'expired', '--evidence', EVIDENCE),
        ('--order', ORDER, '--filled', '0', '--evidence', EVIDENCE),
        ('--state', 'expired', '--filled', '0', '--evidence', EVIDENCE),
        ('--order', ORDER, '--state', 'rejected', '--filled', '0', '--evidence', 'x'),
        ('--order', ORDER, '--state', 'expired', '--filled', '-1', '--evidence', 'x'),
        ('--order', ORDER, '--state', 'expired', '--filled', '1.5', '--evidence', 'x'),
    ],
)
def test_wrong_usage_ends_with_status_two(scene: Scene, arguments: tuple[str, ...]):
    """Each argument is needed, and a state or a share count that is none is refused."""
    ran = scene.run('resolve', *arguments)

    assert ran.status == 2
    assert not (scene.folder / 'state').exists()


def owing_flex(scene: Scene) -> list[str]:
    """Return the batches that still wait for their comparison with the Flex query."""
    ledger = scene.ledger()
    try:
        return [batch.batch_id for batch in ledger.batches_owing_flex(ACCOUNT)]
    finally:
        ledger.close()


def test_shares_the_owner_recorded_still_owe_the_flex_comparison(scene: Scene):
    """No fill is stored for them, and they are the ones Flex most needs to confirm."""
    lost_from_ib(scene)

    assert resolve(scene, 'filled', SHARES).status == 0

    assert batch_state(scene) is BatchState.CLOSED
    assert owing_flex(scene) == [BATCH]


def test_a_batch_resolved_with_nothing_filled_owes_no_comparison(scene: Scene):
    """Nothing filled, by IB's record or the owner's: nothing to compare."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))

    assert resolve(scene).status == 0

    assert owing_flex(scene) == []


def test_a_contradicted_resolution_keeps_every_later_run_from_sending(scene: Scene):
    """The difference stays open, so no batch is prepared, this week or the next."""
    lost_from_ib(scene)
    assert resolve(scene).status == 1
    before = sent_orders(scene.sim)

    for moment in (eastern(MONDAY, '13:00'), eastern(NEXT_SATURDAY, '12:00')):
        scene.set_clock(moment)
        later = scene.run()
        assert later.last_line == 'stopped: a reconciliation difference is open'

    assert sent_orders(scene.sim) == before
    assert scene.ib.open_orders == []


def test_a_resolution_is_recorded_once_and_never_changed(scene: Scene):
    """A final state never changes: a second resolution, the same or another, records nothing."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    assert resolve(scene).status == 0

    for state, filled in (('expired', 0), ('filled', SHARES)):
        again = resolve(scene, state, filled)
        assert (again.status, again.last_line) == (
            0,
            f'nothing to resolve: order {ORDER} is expired with 0 filled',
        )

    assert order_state(scene) == (OrderState.EXPIRED, 0)


def test_part_of_an_order_is_recorded_as_cancelled_with_its_shares(scene: Scene):
    """Fewer shares than the order: cancelled or expired, with the count the owner gives."""
    lost_from_ib(scene)

    ran = resolve(scene, 'cancelled', 10)

    assert f'recorded: order {ORDER} is cancelled with 10 filled' in ran.output
    assert order_state(scene) == (OrderState.CANCELLED, 10)
    assert f'the ledger holds 10 and IB holds {SHARES}' in ran.output
    assert owing_flex(scene) == []
    assert batch_state(scene) is BatchState.SENT


def test_the_end_of_input_leaves_the_order(scene: Scene):
    """A closed standard input answers nothing, which is not the order's id."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))

    ran = scene.run(
        'resolve', '--order', ORDER, '--state', 'expired', '--filled', '0',
        '--evidence', EVIDENCE,
    )  # fmt: skip

    assert (ran.status, ran.last_line) == (
        1,
        f'stopped: order {ORDER} was left as it is',
    )
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_missing_report_is_said_and_the_ledger_still_holds_the_resolution(
    scene: Scene,
):
    """The ledger is the record; the report only repeats it."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    (scene.folder / 'state' / 'reports' / f'{BATCH}.md').unlink()

    ran = resolve(scene)

    assert ran.status == 0
    assert (
        f'note: batch {BATCH} has no report, so only the ledger holds it' in ran.output
    )
    assert order_state(scene) == (OrderState.EXPIRED, 0)


def test_ib_out_of_reach_ends_with_one_line_and_changes_nothing(scene: Scene):
    """Without IB's records the command cannot tell whether the order may still fill."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    state = scene.ib
    state.failing = {'connect'}
    scene.change_ib(state)

    ran = resolve(scene)

    assert ran.status == 1
    assert ran.output.count('\n') == 1
    assert ran.output.startswith('stopped: ')
    assert order_state(scene) == (OrderState.PLANNED, 0)


def waiting_at_the_question(scene: Scene) -> subprocess.Popen[str]:
    """Start `resolve` for the order that never left and return once it asks."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    return scene.start_until_asked(
        'resolve', '--order', ORDER, '--state', 'expired', '--filled', '0',
        '--evidence', EVIDENCE,
    )  # fmt: skip


def test_an_interrupt_at_the_question_leaves_the_order(scene: Scene):
    """Control-C ends the command with one line of its own and records nothing."""
    waiting = waiting_at_the_question(scene)
    waiting.send_signal(signal.SIGINT)

    ran = scene.answer(waiting, '')

    assert ran.status == 1
    assert ran.output == '\nstopped: interrupted; the next run settles what was left\n'
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)


def test_an_order_ib_settles_during_the_question_is_settled_by_ib(scene: Scene):
    """IB's record of a fill that shows after the question wins over the owner's word."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    shown = scene.ib
    hidden = scene.ib
    hidden.completed_orders.clear()
    hidden.executions.clear()
    scene.change_ib(hidden)
    waiting = scene.start_until_asked(
        'resolve', '--order', ORDER, '--state', 'expired', '--filled', '0',
        '--evidence', EVIDENCE,
    )  # fmt: skip
    scene.change_ib(shown)

    ran = scene.answer(waiting, f'{ORDER}\n')

    assert (ran.status, ran.last_line) == (0, 'settled: nothing is left open')
    assert (
        f'nothing to resolve: since the question IB settled order {ORDER} as '
        f'filled with {SHARES} filled'
    ) in ran.output
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    assert batch_state(scene) is BatchState.CLOSED


def test_evidence_that_changes_during_the_question_leaves_the_order(scene: Scene):
    """IB shows a fill under another permanent id after the question: the answer is void."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    shown = scene.ib
    hidden = scene.ib
    hidden.completed_orders.clear()
    hidden.executions.clear()
    scene.change_ib(hidden)
    waiting = scene.start_until_asked(
        'resolve', '--order', ORDER, '--state', 'expired', '--filled', '0',
        '--evidence', EVIDENCE,
    )  # fmt: skip
    shown.executions = [
        dataclasses.replace(execution, perm_id=execution.perm_id + 1)
        for execution in shown.executions
    ]
    scene.change_ib(shown)

    ran = scene.answer(waiting, f'{ORDER}\n')

    assert (ran.status, ran.last_line) == (
        1,
        (
            f'stopped: order {ORDER} was left as it is, because since the question '
            "IB's records of it changed and say: IB holds more than one permanent "
            'id under its reference; look at them and resolve again'
        ),
    )
    assert order_state(scene)[0] not in {OrderState.EXPIRED, OrderState.FILLED}


def test_a_fill_that_shows_under_an_unchanged_conflict_voids_the_answer(scene: Scene):
    """Recovery gives the same reason before and after; IB's records are not the same."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    shown = scene.ib
    (done,) = shown.completed_orders
    other = dataclasses.replace(
        done, perm_id=done.perm_id + 1, status='Cancelled', filled_quantity=0
    )
    hidden = scene.ib
    hidden.completed_orders[:] = [other]
    hidden.executions.clear()
    scene.change_ib(hidden)
    waiting = scene.start_until_asked(
        'resolve', '--order', ORDER, '--state', 'expired', '--filled', '0',
        '--evidence', EVIDENCE,
    )  # fmt: skip
    shown.completed_orders.append(other)
    scene.change_ib(shown)

    ran = scene.answer(waiting, f'{ORDER}\n')

    assert ran.status == 1
    assert "since the question IB's records of it changed" in ran.last_line
    assert order_state(scene)[0] not in {OrderState.EXPIRED, OrderState.FILLED}


def test_one_more_copy_of_a_completed_row_voids_the_answer(scene: Scene):
    """Two equal completed rows before the question, three after: the records changed."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    twice = scene.ib
    twice.completed_orders *= 2
    scene.change_ib(twice)
    waiting = scene.start_until_asked(
        'resolve', '--order', ORDER, '--state', 'expired', '--filled', '0',
        '--evidence', EVIDENCE,
    )  # fmt: skip
    twice.completed_orders.append(twice.completed_orders[0])
    scene.change_ib(twice)

    ran = scene.answer(waiting, f'{ORDER}\n')

    assert ran.status == 1
    assert "since the question IB's records of it changed" in ran.last_line
    assert order_state(scene)[0] not in {OrderState.EXPIRED, OrderState.FILLED}


def test_an_order_that_appears_at_ib_during_the_question_is_left(scene: Scene):
    """The owner may take any time to answer, so IB is read again after the answer."""
    waiting = waiting_at_the_question(scene)
    state = scene.ib
    state.open_orders.append(
        BrokerOrder(
            ORDER, 900001, 1, 17, SPY, Side.BUY, SHARES, 'MKT', 'OPG', 'Inactive', 0
        )
    )
    scene.change_ib(state)

    ran = scene.answer(waiting, f'{ORDER}\n')

    assert (ran.status, ran.last_line) == (
        1,
        LISTED_SINCE,
    )
    assert order_state(scene) == (OrderState.SUBMITTED, 0)
