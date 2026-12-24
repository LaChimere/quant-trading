"""What the paper checks say when the rule trades late, or data does (design 7.1).

The weeks are those of `test_paper_gate`: a rule that rotates by itself, with
statements made from what the simulated IB holds.
"""

from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from random import Random
lazy from collections.abc import Callable
lazy from pathlib import Path

import pytest

from quant_trading.broker.port import BrokerError
from quant_trading.data.snapshots import Series
from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState
from quant_trading.run import paper
from quant_trading.run.schedule import weekly_evaluation_day
from tests.e2e_tests.scenario import SPY, Ran
from tests.e2e_tests.test_paper_gate import CAP, FLIPS, Months, verdict, weeks
from tests.e2e_tests.test_reserve import SGOV, Rotation, run_with

SOLD = date(2026, 11, 30)
"""SGOV is sold, after the check of 2026-11-27 said to go back into SPY."""
FLIPS_BACK = weeks('up', 'up', 'down', 'up', 'up', 'up', 'up', 'up')
"""Out at the check of 2026-11-13 and back in a week later."""


def line(lines: list[str], number: int) -> str:
    """Return one check's line."""
    return next(item for item in lines if item.startswith(f'{number}. '))


def climbing(folder: Path) -> Months:
    """Let SPY rise 3% a day in the week in which the rule buys it back."""
    return Months(
        Rotation(folder),
        weeks('up', 'up', 'down', 'down', 'up', 'jump', 'up', 'up'),
    )


@pytest.mark.parametrize(('evenings', 'cost'), [(0, '0.00'), (1, '0.02'), (2, '0.05')])
def test_an_evening_missed_in_a_rotation_shows_in_both_checks(
    tmp_path: Path, evenings: int, cost: str
):
    """The buy waits for the evening's run; each one missed is a day out of SPY."""
    months = climbing(tmp_path)
    months.asleep = {SOLD + timedelta(days=n) for n in range(evenings)}

    months.live()

    lines = months.readiness()
    expected = 'FAIL' if evenings else 'PASS'
    assert verdict(lines, 4) == expected, lines
    worst = Decimal(line(lines, 4).split('max ')[1].split('%')[0]) / 100
    assert Decimal(cost) <= worst < Decimal(cost) + Decimal('0.02')
    assert verdict(lines, 3) != 'PASS' or not evenings, lines
    if evenings:
        assert f'{evenings} unknown' in line(lines, 3)


def late(months: Months, evenings: set[date], *, broken: bool = False) -> None:
    """Withhold SPY's bar on some evenings, on every try; SGOV fails too if `broken`."""
    normal = months.tick

    def timed_out() -> None:
        message = 'simulated timeout of SGOV'
        raise BrokerError(message)

    def tick(at: datetime) -> Ran:
        local = at.astimezone(paper.REPORT_ZONE)
        if local.date() not in evenings or local.hour < 16:
            return normal(at)
        scene = months.rotation.scene
        state = scene.ib
        state.bars[SPY, Series.TRADES].pop()
        scene.change_ib(state)
        happenings: dict[tuple[str, int], Callable[[], None]] = (
            {('daily_bars', 3): timed_out} if broken else {}
        )
        ran = Ran(1, '')
        for minutes in (0, 30, 60):
            scene.set_clock(at + timedelta(minutes=minutes))
            ran = run_with(scene, happenings)
            assert ran.status == 1, ran.output
        return ran

    months.tick = tick


@pytest.mark.parametrize('broken', [False, True])
def test_a_delay_is_on_record_whatever_fails_after_it(tmp_path: Path, *, broken: bool):
    """SPY's bar is late; that SGOV then times out does not make it on time."""
    months = Months(Rotation(tmp_path), FLIPS)
    day = date(2026, 11, 16)
    late(months, {day}, broken=broken)

    months.live()

    lines = months.readiness()
    assert f'delay retry: 0 handled, 1 FAILED ({day})' in line(lines, 2)
    assert verdict(lines, 2) == 'FAIL', lines


def test_a_buy_after_the_deadline_is_late_and_said_once(tmp_path: Path):
    """No bar on three evenings: the rule still buys on the fourth session.

    It has not failed to buy even once, so it goes on. The checks count from
    the sale, and the third session was the last on time.
    """
    months = Months(Rotation(tmp_path), FLIPS)
    late(months, {date(2026, 11, day) for day in (16, 17, 18)})
    judged = date(2026, 12, 4)

    months.live(until=judged)

    assert months.sent()[2:4] == [('sell', SPY), ('buy', SGOV)]
    lines = months.readiness(judged)
    assert [text for text in lines if 'missing order' in text or 'late' in text] == [
        line(lines, 3),
        (
            f'2026-11-19 ET: late purchase for the rotation of qt-paper-20261113-1, '
            f'contract {SGOV}: due by 2026-11-19, bought on 2026-11-20'
        ),
    ]
    assert '3 failed' in line(lines, 3)
    assert 'missing targets 0, late purchases 1' in line(lines, 3)
    assert verdict(lines, 3) == 'FAIL'


def test_a_rotation_sold_in_two_parts_is_reported_once(tmp_path: Path):
    """Two batches of it were approved and wait for the same buy."""
    months = Months(Rotation(tmp_path), FLIPS)
    for day in months.sgov:
        if day >= date(2026, 11, 16):
            months.sgov[day] = Decimal('100.50')
    months.asleep = {date(2026, 11, day) for day in (17, 18, 19)}

    months.live(
        until=date(2026, 12, 4), fills=lambda _day: {'qt-paper-20261113-1-1': 10}
    )

    lines = months.readiness(date(2026, 12, 4))
    assert sum('missing order' in text for text in lines) <= 1, lines


def test_a_buy_given_up_does_not_stay_in_the_model(tmp_path: Path):
    """Three buys of SPY do not fill, and the next weekly check says to be out.

    The model bought it. The approved batch's target of no SPY applies to the
    model as well, so the deviation stops growing there.
    """
    months = Months(
        Rotation(tmp_path),
        weeks('up', 'up', 'down', 'up', 'down', 'down', 'down', 'down'),
    )
    bought = {f'qt-paper-202611{day}-1-1': 0 for day in (23, 24, 25)}

    months.live(fills=lambda _day: bought)

    replayed = (
        months.command(
            'paper-replay', at=months.days[-1].closes + timedelta(minutes=30)
        )
        if months.readiness()
        else ''
    )
    rows = {
        text.split()[0]: Decimal(text.split()[4].rstrip('%'))
        for text in replayed.splitlines()
        if text.startswith('2026-12') and '%' in text
    }
    settled = [gap for day, gap in rows.items() if day >= '2026-12-02']
    assert max(settled) - min(settled) < Decimal('0.02'), rows


def test_no_run_is_due_after_the_buys_were_given_up(tmp_path: Path):
    """They failed on Tuesday, Wednesday and Thursday; that evening has nothing to do.

    What fails the check is the orders, not the evening on which the rule stops.
    """
    months = Months(Rotation(tmp_path), FLIPS)
    failed = {f'qt-paper-202611{day}-1-1': 0 for day in (16, 17, 18)}
    judged = date(2026, 12, 4)

    months.live(until=judged, fills=lambda _day: failed)

    text = line(months.readiness(judged), 3)
    assert '0 failed, 0 unknown' in text
    assert 'incomplete orders 3, missing targets 0, late purchases 0' in text
    assert verdict([text], 3) == 'FAIL'


def test_spys_ex_date_is_not_denied_before_it_was_looked_for(tmp_path: Path):
    """While the rule is out no statement shows it, and prices come with the runs."""
    months = Months(Rotation(tmp_path), FLIPS)
    months.live(until=date(2026, 11, 19))

    lines = months.readiness(date(2026, 11, 19))

    text = line(lines, 2)
    assert 'SPY ex: 证据期内未发生' not in text
    assert 'SPY ex: 尚未核对到 2026-11-18' in text


def test_a_new_weekly_decision_ends_the_waiting(tmp_path: Path):
    """SPY goes on Wednesday only, two evenings are missed, and Friday says back in.

    The buy of SGOV was due by the Monday after, when the new decision fills.
    """
    months = Months(Rotation(tmp_path), FLIPS_BACK)
    months.asleep = {date(2026, 11, 18), date(2026, 11, 19)}
    judged = date(2026, 12, 4)

    months.live(
        until=judged,
        fills=lambda _day: {'qt-paper-20261113-1-1': 0, 'qt-paper-20261116-1-1': 0},
    )

    lines = months.readiness(judged)
    assert not [text for text in lines if 'missing order' in text or 'due by' in text]
    assert 'missing targets 0, late purchases 0' in line(lines, 3)
    assert '2 unknown, first gap 2026-11-18 run' in line(lines, 3)


def test_an_owner_who_takes_over_leaves_nothing_for_the_evenings(tmp_path: Path):
    """After a manual batch the rule waits for its next weekly check; so do the checks."""
    months = Months(Rotation(tmp_path), FLIPS_BACK)
    monday, judged = date(2026, 11, 16), date(2026, 11, 25)
    normal = months.tick

    def tick(at: datetime) -> Ran:
        if at.astimezone(paper.REPORT_ZONE).date() != monday or at.hour < 20:
            return normal(at)
        scene = months.rotation.scene
        scene.set_clock(at)
        arguments = 'run', '--manual-target', f'{SGOV}=26'
        ran = run_with(scene, {}, *arguments, answers='qt-paper-20261116-1\n')
        assert ran.status == 0, ran.output
        return ran

    months.tick = tick

    months.live(until=judged)

    with closing(months.rotation.scene.ledger()) as ledger:
        batch = ledger.batch('qt-paper-20261116-1')
    assert (batch.manual, batch.state) == (True, BatchState.CLOSED)
    text = line(months.readiness(judged), 3)
    assert '0 failed' in text
    # What is unknown is from before the launch.
    assert 'first gap 2026-10-29 settle' in text


@pytest.mark.parametrize('seed', range(6))
def test_random_evenings_and_fills_agree_with_what_ib_holds(tmp_path: Path, seed: int):
    """The oracle reads IB's executions alone: what was out of the market, and when."""
    random = Random(seed)  # noqa: S311 - reproducible stories
    months = Months(
        Rotation(tmp_path),
        weeks('up', *random.choices(['up', 'down'], k=7)),
        fee=Decimal(1),
    )
    judged = date(2026, 12, 17)
    days = [session.day for session in months.days if session.day < judged]
    months.asleep = {
        day
        for day in days
        if seed % 3 and day != weekly_evaluation_day(day) and random.random() < 0.3
    }

    def fills(_day: date) -> dict[str, int]:
        orders = months.rotation.scene.ib.open_orders
        return {
            order.order_ref: 0
            for order in orders
            if seed % 3 == 2 and random.random() < 0.3
        }

    months.live(until=judged, fills=fills)

    lines = months.readiness(judged)
    executions = months.rotation.scene.ib.executions
    waiting: set[date] = set()
    for day in days[1:]:
        invested = sum(
            (item.quantity if item.side is Side.BUY else -item.quantity)
            * (months.spy if item.contract_id == SPY else months.sgov)[day]
            for item in executions
            if item.at.date() <= day
        )
        if invested < CAP * Decimal('0.8'):
            waiting.add(day)
    missed = {day for day in waiting & months.asleep if day > date(2026, 11, 19)}
    assert not missed or verdict(lines, 3) != 'PASS', (missed, lines)
    if not seed % 3:
        assert [verdict(lines, number) for number in (1, 3, 4)] == ['PASS'] * 3, lines
        assert 'max 0.0000%' in line(lines, 4)
    reported = [text for text in lines if 'missing order' in text or 'due by' in text]
    assert len({text.split('qt-paper-')[1].split(',')[0] for text in reported}) == len(
        reported
    )
