"""Settling from the Flex report, as a real process against simulated ports.

Design sections 4.1 and 4.10. The week is the one of `test_rebalance`: the
fill session is Monday 2026-12-07, and the report that covers it is made on
Tuesday. All values are invented.
"""

import dataclasses
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.broker.flex import FlexReport, FlexTrade
from quant_trading.orders.states import BatchState, OrderState
from tests.e2e_tests.scenario import ACCOUNT, SPY, Scene, eastern, falling_week, rising
from tests.e2e_tests.sim import FLEX, sent_orders
from tests.e2e_tests.test_rebalance import (
    BATCH,
    FRIDAY,
    MONDAY,
    NEXT_FRIDAY,
    NEXT_MONDAY,
    NEXT_SATURDAY,
    ORDER,
    SATURDAY,
    SHARES,
    batch_state,
    open_market,
    order_state,
)
from tests.e2e_tests.test_resolve import never_sent, resolve
from tests.simulation.flex import (
    NOT_SET_UP,
    as_trade,
    save_failure,
    save_report,
    times_asked,
)

if TYPE_CHECKING:
    from pathlib import Path

TUESDAY, NEXT_TUESDAY = date(2026, 12, 8), date(2026, 12, 15)
SELL = 'qt-paper-20261211-1'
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
    save_report(scene.sim / FLEX, report, ACCOUNT)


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


def report_of(scene: Scene, made: date, *trades: FlexTrade) -> None:
    """Let the Flex source hold the report made on a day, of the week before it."""
    report = FlexReport(
        made - timedelta(days=7),
        made - timedelta(days=1),
        eastern(made, '06:00'),
        trades,
    )
    save_report(scene.sim / FLEX, report, ACCOUNT)


def proven_week(scene: Scene) -> None:
    """Fill the first week's order and let Tuesday's report agree with the API.

    That comparison is the proof that the Flex query shows the program's
    trades under their references (design section 4.10).
    """
    trades = filled_on_monday(scene)
    assert scene.run('settle').status == 0
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene, *trades)
    assert scene.run('settle').status == 0
    assert owing(scene) == []


def test_an_order_that_never_left_expires_from_flex_without_the_owner(scene: Scene):
    """The dead end of a crash before sending ends once a report covers the session.

    The account's first week proved the query, so a report without a trade
    of the order says that it did not fill. A later run sends nothing for it.
    """
    proven_week(scene)
    scene.set_closes(falling_week(rising(FRIDAY), NEXT_FRIDAY))
    scene.set_clock(eastern(NEXT_SATURDAY, '12:00'))
    scene.control(answer='crash_before_sending')
    scene.approve(SELL)
    scene.control()
    scene.set_clock(eastern(NEXT_MONDAY, '12:00'))
    monday = scene.run('settle')
    asked = times_asked(scene.sim / FLEX)
    scene.set_clock(eastern(NEXT_TUESDAY, '12:00'))
    report_of(scene, NEXT_TUESDAY)

    ran = scene.run('settle')
    later = scene.run()

    assert monday.status == 1
    assert times_asked(scene.sim / FLEX) == asked + 1
    assert (ran.status, ran.last_line) == (0, FREE)
    assert f'closed batch {SELL}' in ran.output
    assert 'note:' not in ran.output
    assert order_state(scene, f'{SELL}-1') == (OrderState.EXPIRED, 0)
    assert batch_state(scene, SELL) is BatchState.CLOSED
    assert owing(scene) == []
    assert later.status == 0
    assert [line['ref'] for line in sent_orders(scene.sim)] == [ORDER]
    assert scene.ib.positions == {SPY: SHARES}
    scene.check_rules()


def test_before_the_query_is_proven_absence_settles_nothing_and_resolve_still_works(
    scene: Scene,
):
    """No report of this account has agreed with the API yet, so the owner decides."""
    never_sent(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene)

    ran = scene.run('settle')
    resolved = resolve(scene)

    assert ran.status == 1
    assert (
        f'note: the Flex report shows {ORDER} with 0 of {SHARES} filled' in ran.output
    )
    assert f'unfinished: {ORDER} is submit_unknown' in ran.output
    assert (resolved.status, resolved.last_line) == (0, FREE)
    assert order_state(scene) == (OrderState.EXPIRED, 0)


@pytest.mark.parametrize('proven', [True, False])
def test_a_fill_flex_shows_under_an_altered_reference_goes_to_the_owner(
    scene: Scene, *, proven: bool
):
    """The report must not expire a filled order; the owner can still record the fill."""
    if proven:
        proven_week(scene)
        scene.set_closes(falling_week(rising(FRIDAY), NEXT_FRIDAY))
        scene.set_clock(eastern(NEXT_SATURDAY, '12:00'))
        batch, day, made = SELL, NEXT_MONDAY, NEXT_TUESDAY
    else:
        batch, day, made = BATCH, MONDAY, TUESDAY
    order = f'{batch}-1'
    assert scene.approve(batch).status == 0
    open_market(scene, day)
    (execution,) = [e for e in scene.ib.executions if e.order_ref == order]
    forget(scene)
    scene.set_clock(eastern(made, '12:00'))
    report_of(scene, made, as_trade(execution, order_ref=order[:-2]))

    ran = scene.run('settle')
    resolved = resolve(scene, 'filled', SHARES, order=order)

    assert ran.status == 1
    assert (
        f'needs the owner: {order}: the Flex report holds a trade in its instrument '
        "on its fill session under a reference that is none of the ledger's orders for them"
    ) in ran.output
    assert order_state(scene, order)[0] is not OrderState.EXPIRED
    assert (resolved.status, resolved.last_line) == (0, FREE)
    assert order_state(scene, order) == (OrderState.FILLED, SHARES)


def test_fills_an_unproven_report_adds_are_counted_on_the_order_at_once(scene: Scene):
    """The report does not settle the order, and the 7 shares it shows are on its row."""
    assert scene.approve(BATCH).status == 0
    open_market(scene, fills={ORDER: 7})
    tuesdays_report(scene, *(as_trade(execution) for execution in scene.ib.executions))
    forget(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))

    ran = scene.run('settle')

    assert ran.status == 1
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 7)


def test_a_filled_order_an_unproven_report_does_not_show_is_not_expired(scene: Scene):
    """IB holds the shares and the report is empty: no difference, and resolve works."""
    filled_on_monday(scene)
    forget(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene)

    ran = scene.run('settle')
    resolved = resolve(scene, 'filled', SHARES)

    assert ran.status == 1
    assert 'open difference' not in ran.output
    assert order_state(scene)[1] == SHARES
    assert (resolved.status, resolved.last_line) == (0, FREE)


def test_a_report_made_on_the_session_day_or_of_other_days_settles_nothing(
    scene: Scene,
):
    """Read on Tuesday, a report IB made on Monday, or one without Monday, is no cover."""
    trades = filled_on_monday(scene)
    forget(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))
    early = FlexReport(date(2026, 12, 1), MONDAY, eastern(MONDAY, '23:59'), trades)
    save_report(scene.sim / FLEX, early, ACCOUNT)
    made_early = scene.run('settle')
    other = FlexReport(TUESDAY, TUESDAY, eastern(TUESDAY, '06:00'), ())
    save_report(scene.sim / FLEX, other, ACCOUNT)
    other_days = scene.run('settle')

    assert (made_early.status, other_days.status) == (1, 1)
    assert 'note:' not in made_early.output + other_days.output
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)


def test_a_report_the_parser_refuses_settles_nothing_and_is_named(scene: Scene):
    """An Activity query's report holds no row the program reads; it is not an empty one."""
    filled_on_monday(scene)
    forget(scene)
    scene.set_clock(eastern(TUESDAY, '12:00'))
    tuesdays_report(scene)
    path = scene.sim / FLEX
    path.write_bytes(path.read_bytes().replace(b'type="TCF"', b'type="AF"'))

    ran = scene.run('settle')

    assert ran.status == 1
    assert (
        'note: the Flex report was not read: the Flex report is not that of a '
        'Trade Confirmation Flex query'
    ) in ran.output
    assert order_state(scene) == (OrderState.SUBMIT_UNKNOWN, 0)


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
