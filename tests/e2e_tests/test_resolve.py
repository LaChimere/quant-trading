"""The `resolve` command as a real process against the simulated IB (design section 4.1).

The owner records how an order ended when IB's records cannot settle it. The
week is the one of `test_rebalance`: evaluation on Friday 2026-12-04, the fill
on Monday 2026-12-07. All values are invented.
"""

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState, OrderState, Source
from tests.e2e_tests.scenario import SPY, Scene, eastern, rising
from tests.e2e_tests.test_rebalance import (
    BATCH,
    FRIDAY,
    MONDAY,
    ORDER,
    SATURDAY,
    SHARES,
    batch_state,
    open_market,
    order_state,
)

if TYPE_CHECKING:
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
    assert order_state(scene)[0] in {OrderState.PLANNED, OrderState.SUBMIT_UNKNOWN}


def test_an_order_ib_lists_as_open_is_not_resolved(scene: Scene):
    """It rests at IB after its session too, here held back; the owner cancels it first."""
    assert scene.approve(BATCH).status == 0
    scene.set_clock(eastern(MONDAY, '12:00'))

    ran = resolve(scene)

    assert ran.status == 1
    assert 'because IB lists it as open' in ran.last_line
    assert order_state(scene)[0] in {OrderState.SUBMITTED, OrderState.PARTIALLY_FILLED}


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
        ({'evidence': '   '}, 'stopped: the evidence must be 1 to 500 characters'),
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


def test_resolve_needs_all_four_arguments(scene: Scene):
    """Usage errors end with status 2 before anything is opened."""
    ran = scene.run('resolve', '--order', ORDER, '--state', 'rejected')

    assert ran.status == 2
