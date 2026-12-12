"""Settling from the Flex report, as a real process against simulated ports.

Design sections 4.1 and 4.10. The week is the one of `test_rebalance`: the
fill session is Monday 2026-12-07, and the report that covers it is made on
Tuesday. All values are invented.
"""

import dataclasses
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.broker.flex import FlexReport, FlexTrade
from quant_trading.orders.states import BatchState, OrderState
from tests.e2e_tests.scenario import ACCOUNT, Scene, eastern, rising
from tests.e2e_tests.sim import FLEX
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
from tests.e2e_tests.test_resolve import never_sent
from tests.simulation.flex import (
    NOT_SET_UP,
    as_trade,
    save_failure,
    save_report,
    times_asked,
)

if TYPE_CHECKING:
    from pathlib import Path

TUESDAY = date(2026, 12, 8)
NOT_READ = f'note: the Flex report was not read: {NOT_SET_UP}'
FREE = 'settled: nothing is left open'


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene on the Saturday after a rising week: the rule says buy."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    return scene


def tuesdays_report(scene: Scene, *trades: FlexTrade) -> None:
    """Let the Flex source hold Tuesday's report of the days up to Monday."""
    made = eastern(TUESDAY, '06:00')
    report = FlexReport(date(2026, 12, 1), MONDAY, made, trades)
    save_report(scene.sim / FLEX, report)


def filled_on_monday(scene: Scene) -> tuple[FlexTrade, ...]:
    """Send the order and fill it; return its executions as Flex shows them."""
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    return tuple(as_trade(execution) for execution in scene.ib.executions)


def forget(scene: Scene) -> None:
    """Let IB stop listing the completed order and its executions, as it does in time."""
    state = scene.ib
    state.completed_orders, state.executions = [], []
    scene.change_ib(state)


def owing(scene: Scene) -> list[str]:
    """Return the closed batches that still owe their comparison with Flex."""
    ledger = scene.ledger()
    try:
        return [batch.batch_id for batch in ledger.batches_owing_flex(ACCOUNT)]
    finally:
        ledger.close()


def test_an_order_that_never_left_expires_from_flex_without_the_owner(scene: Scene):
    """The dead end of a crash before sending ends once a report covers the session."""
    never_sent(scene)
    scene.set_clock(eastern(MONDAY, '12:00'))
    monday = scene.run('settle')
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene)

    ran = scene.run('settle')

    assert monday.status == 1
    assert times_asked(scene.sim / FLEX) == 1
    assert (ran.status, ran.last_line) == (0, FREE)
    assert f'closed batch {BATCH}' in ran.output
    assert 'note:' not in ran.output
    assert order_state(scene) == (OrderState.EXPIRED, 0)
    assert batch_state(scene) is BatchState.CLOSED
    assert owing(scene) == []
    scene.check_rules()


def test_without_a_flex_query_the_order_waits_and_the_owner_is_told_why(scene: Scene):
    """An installation without a query runs as before, and says what it lacks."""
    never_sent(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))

    ran = scene.run('settle')

    assert ran.status == 1
    assert f'unfinished: {ORDER} is submit_unknown' in ran.output
    assert NOT_READ in ran.output
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_fill_ib_no_longer_lists_is_read_from_flex(scene: Scene):
    """No run settled the order on its day; the next day only Flex has the fill."""
    trades = filled_on_monday(scene)
    forget(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene, *trades)

    ran = scene.run('settle')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert order_state(scene) == (OrderState.FILLED, SHARES)
    ledger = scene.ledger()
    try:
        origins = [fill.origin for fill in ledger.fills(ORDER)]
    finally:
        ledger.close()
    assert origins == ['flex']
    assert owing(scene) == []
    scene.check_rules()


def test_a_batch_closed_from_the_api_is_compared_with_flex_at_the_next_run(
    scene: Scene,
):
    """Monday's run closes the batch from the API; Tuesday's finds Flex agreeing."""
    trades = filled_on_monday(scene)
    monday = scene.run('settle')
    owed = owing(scene)
    forget(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene, *trades)

    ran = scene.run('settle')

    assert (monday.status, owed) == (0, [BATCH])
    assert (ran.status, ran.last_line) == (0, FREE)
    assert owing(scene) == []
    assert times_asked(scene.sim / FLEX) == 1
    scene.run('settle')
    assert times_asked(scene.sim / FLEX) == 1


def test_a_price_flex_shows_otherwise_blocks_the_account(scene: Scene):
    """A difference between the API's fill and Flex stops new batches (section 4.1)."""
    (trade,) = filled_on_monday(scene)
    scene.run('settle')
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene, dataclasses.replace(trade, price=Decimal('431.50')))

    ran = scene.run('settle')
    again = scene.run()

    assert (ran.status, ran.last_line) == (
        1,
        'stopped: a reconciliation difference is open',
    )
    assert 'differs between the ledger and the Flex report' in ran.output
    assert (again.status, again.last_line) == (ran.status, ran.last_line)
    assert owing(scene) == []


def test_a_flex_service_that_refuses_stops_nothing_and_is_named(scene: Scene):
    """The comparison is owed until a report can be read; the account stays free."""
    filled_on_monday(scene)
    scene.run('settle')
    scene.set_clock(eastern(TUESDAY, '12:00'))
    save_failure(scene.sim / FLEX, 'the token has expired')

    ran = scene.run('settle')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert 'note: the Flex report was not read: the token has expired' in ran.output
    assert owing(scene) == [BATCH]
