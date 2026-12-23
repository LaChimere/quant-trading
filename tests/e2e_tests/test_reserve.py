"""The rule with a reserve instrument, tick by tick (design section 4.2).

The rule holds 90% SPY and 10% SGOV, or 99% SGOV, and never sells and buys
in one batch. The week: evaluation on Friday 2026-12-04, fill on Monday
2026-12-07, and a follow-up batch evaluated on Monday that fills on Tuesday.
The account is smaller than the capital cap, so its cash is what binds.
"""

import dataclasses
import json
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.data.snapshots import Bar, Series
from quant_trading.run.schedule import exchange_sessions
from tests.e2e_tests.scenario import (
    ACCOUNT,
    FIRST_BAR,
    HOURS,
    QQQ,
    SPY,
    Ran,
    Scene,
    eastern,
    rising,
)
from tests.e2e_tests.sim import YAHOO, run_auction, sent_orders

if TYPE_CHECKING:
    from pathlib import Path

    from quant_trading.orders.states import BatchState

SGOV = 100000001
"""Invented; the real contract id is read from IB."""
FRIDAY, MONDAY, TUESDAY = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
WEDNESDAY, THURSDAY = date(2026, 12, 9), date(2026, 12, 10)
NEXT_FRIDAY = date(2026, 12, 11)
SPY_PRICE, SGOV_PRICE = Decimal('430.00'), Decimal('100.00')
PRICES = {SPY: SPY_PRICE, SGOV: SGOV_PRICE}
FIRST, SECOND = 'qt-paper-20261204-1', 'qt-paper-20261207-1'
THIRD = 'qt-paper-20261208-1'

RESERVE = f"""\
[strategy.reserve]
contract_id = {SGOV}
hold_weight = "0.90"
hold_reserve_weight = "0.10"
out_reserve_weight = "0.99"
band = "0.05"

[capital]"""
INSTRUMENT = f"""\
[[instruments]]
contract_id = {SGOV}
yahoo_symbol = "SGOV"
nautilus_instrument = "SGOV.ARCA"

[strategy]"""


class Rotation:
    """A scene whose rule keeps a reserve, with a price of its own per instrument."""

    def __init__(self, folder: Path) -> None:
        """Lay out the account with cash and no position."""
        self.scene = Scene(folder)
        config = self.scene.config
        text = config.read_text(encoding='utf-8')
        text = text.replace('[strategy]', INSTRUMENT).replace('[capital]', RESERVE)
        config.write_text(text, encoding='utf-8')
        state = self.scene.ib
        state.hours[SGOV] = HOURS
        self.scene.change_ib(state)

    def own(self, *, spy: int, sgov: int, cash: str) -> None:
        """Give the account its opening positions, known to the ledger, and its cash."""
        at = eastern(FRIDAY, '10:00')
        self.scene.set_clock(at)
        assert self.scene.run('settle').status == 0
        for contract_id, shares in ((SPY, spy), (SGOV, sgov)):
            if shares:
                self.scene.hold(contract_id, shares, at)
        state = self.scene.ib
        state.summary = dataclasses.replace(state.summary, total_cash=Decimal(cash))
        self.scene.change_ib(state)

    def market(
        self,
        last: date,
        *,
        above: bool,
        prices: dict[int, Decimal] = PRICES,
        accrued: str = '0',
        dividend: int | None = None,
        yahoo: tuple[int, ...] = (SPY, SGOV),
        yahoo_dividend: bool = False,
    ) -> None:
        """Give both sources their closes up to `last`.

        SPY rises or falls to 430 on the Friday, so `above` is that day's
        signal, and stays at its price after it. `dividend` names an instrument that
        IB says went ex-dividend on `last`; `yahoo` those yfinance answers for.
        """
        days = [session.day for session in exchange_sessions(FIRST_BAR, last)]
        climb = rising(FRIDAY)
        spy = climb if above else {day: 2 * SPY_PRICE - climb[day] for day in climb}
        spy |= {day: prices[SPY] for day in days if day > FRIDAY}
        closes = {SPY: spy, SGOV: dict.fromkeys(days, SGOV_PRICE)}
        closes[SGOV][last] = prices[SGOV]
        state = self.scene.ib
        answer: dict[str, Any] = {}
        for contract_id, symbol in ((SPY, 'SPY'), (SGOV, 'SGOV')):
            series = closes[contract_id]
            for kind in (Series.TRADES, Series.ADJUSTED_LAST):
                stepped = kind is Series.ADJUSTED_LAST and contract_id == dividend
                state.bars[contract_id, kind] = [
                    Bar(day, value, value, value, value)
                    for day, close in series.items()
                    for value in (
                        close * Decimal('0.99') if stepped and day < last else close,
                    )
                ]
            if contract_id in yahoo:
                paid = yahoo_dividend and contract_id == dividend
                answer[symbol] = {
                    'closes': {str(day): str(close) for day, close in series.items()},
                    'dividend_days': [str(last)] if paid else [],
                    'split_factors': {},
                }
        worth = state.summary.total_cash + sum(
            shares * prices.get(contract_id, Decimal(0))
            for contract_id, shares in state.positions.items()
        )
        state.summary = dataclasses.replace(
            state.summary, net_liquidation=worth + Decimal(accrued)
        )
        self.scene.change_ib(state)
        (self.scene.sim / YAHOO).write_text(json.dumps(answer))

    def tick(self, day: date, clock: str) -> Ran:
        """Run one tick at a time of a day."""
        self.scene.set_clock(eastern(day, clock))
        return self.scene.run('scheduled')

    def fill(
        self,
        day: date,
        *,
        fills: dict[str, int] | None = None,
        prices: dict[int, Decimal] = PRICES,
    ) -> None:
        """Run a day's opening auction and the tick that settles it."""
        run_auction(self.scene.sim, at=eastern(day, '09:30'), price=prices, fills=fills)
        settled = self.tick(day, '09:41')
        assert settled.status == 0, settled.output
        assert self.scene.ib.summary.total_cash >= 0, 'the account borrowed'

    def sent(self) -> list[tuple[str, str, int, int]]:
        """Return what reached IB: batch, side, contract and shares."""
        return [
            (
                line['ref'].rsplit('-', 1)[0],
                line['side'],
                line['contract'],
                line['quantity'],
            )
            for line in sent_orders(self.scene.sim)
        ]

    def held(self) -> dict[int, int]:
        """Return the positions at IB."""
        return {
            key: shares for key, shares in self.scene.ib.positions.items() if shares
        }

    def states(self, day: date) -> list[BatchState]:
        """Return the states of a day's batches."""
        ledger = self.scene.ledger()
        try:
            return [batch.state for batch in ledger.batches_on(ACCOUNT, day)]
        finally:
            ledger.close()


@pytest.fixture
def rotation(tmp_path: Path) -> Rotation:
    """Lay out the scene; each test sets the holdings and the market."""
    return Rotation(tmp_path)


def test_from_cash_both_are_bought_in_one_batch(rotation: Rotation):
    """Nothing is to be sold, so nothing waits; the weights add up to the whole capital."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=True, accrued='60')

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    assert rotation.sent() == [(FIRST, 'buy', SPY, 39), (FIRST, 'buy', SGOV, 18)]
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=True)
    idle = rotation.tick(MONDAY, '16:12')
    assert 'no batch is prepared' in idle.last_line
    assert rotation.states(MONDAY) == []


def test_from_holding_to_out_sells_first_and_buys_the_next_day(rotation: Rotation):
    """SPY goes on Monday, SGOV comes on Tuesday, and the rest of the week is quiet."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)

    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SPY, 40)]
    report = rotation.scene.report(FIRST)
    assert f'buy 170 of contract {SGOV}' in report
    assert 'waits for a later batch' in report

    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    ran = rotation.tick(MONDAY, '16:12')
    assert ran.status == 0, ran.output
    assert rotation.sent()[1:] == [(SECOND, 'buy', SGOV, 170)]
    assert f'Follows batch {FIRST}, which sold first' in rotation.scene.report(SECOND)

    rotation.fill(TUESDAY)
    rotation.market(TUESDAY, above=False)
    assert 'no batch is prepared' in rotation.tick(TUESDAY, '16:12').last_line
    assert rotation.held() == {SGOV: 188}
    rotation.scene.check_rules()


def test_from_out_to_holding_buys_with_what_the_sell_brought(rotation: Rotation):
    """SPY rises before the follow-up, which sizes the buy at the new price."""
    rotation.own(spy=0, sgov=187, cash='200')
    rotation.market(FRIDAY, above=True)

    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SGOV, 169)]

    rotation.fill(MONDAY)
    dearer = PRICES | {SPY: Decimal('440.00')}
    rotation.market(MONDAY, above=True, prices=dearer, accrued='65')
    ran = rotation.tick(MONDAY, '16:12')
    assert ran.status == 0, ran.output
    assert rotation.sent()[1:] == [(SECOND, 'buy', SPY, 38)]

    rotation.fill(TUESDAY, prices=dearer)
    assert rotation.held() == {SPY: 38, SGOV: 18}
    rotation.scene.check_rules()


def test_the_follow_up_keeps_the_weeks_signal(rotation: Rotation):
    """A Monday close on the other side of the average changes nothing until Friday."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)

    jump = PRICES | {SPY: Decimal('470.00')}
    rotation.market(MONDAY, above=False, prices=jump)
    assert rotation.tick(MONDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [(SECOND, 'buy', SGOV, 170)]
    assert f'Close of {FRIDAY}' in rotation.scene.report(SECOND)


@pytest.mark.parametrize(('filled', 'left'), [(0, 40), (15, 25)])
def test_a_sell_that_did_not_fill_is_finished_before_anything_is_bought(
    rotation: Rotation, filled: int, left: int
):
    """The buy waits another day, however much cash the first part brought."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': filled})

    rotation.market(MONDAY, above=False)
    assert rotation.tick(MONDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [(SECOND, 'sell', SPY, left)]
    rotation.fill(TUESDAY)

    rotation.market(TUESDAY, above=False)
    assert rotation.tick(TUESDAY, '16:12').status == 0
    assert rotation.sent()[2:] == [(THIRD, 'buy', SGOV, 170)]
    rotation.fill(WEDNESDAY)
    assert rotation.held() == {SGOV: 188}
    rotation.scene.check_rules()


def test_a_resting_sell_keeps_the_follow_up_away(rotation: Rotation):
    """Without IB's record of how the sell ended, no buy is prepared."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.market(MONDAY, above=False)

    ran = rotation.tick(MONDAY, '16:12')

    assert ran.status == 1
    assert 'not final yet' in ran.last_line
    assert len(rotation.sent()) == 1


def test_weights_within_the_band_are_left_alone(rotation: Rotation):
    """SPY at 94.6% of the capital is off by less than five points."""
    rotation.own(spy=44, sgov=10, cash='80')
    rotation.market(FRIDAY, above=True)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.last_line.startswith(f'nothing to do: batch {FIRST}')
    assert 'within the band of 0.05' in rotation.scene.report(FIRST)
    assert rotation.sent() == []


def test_weights_beyond_the_band_are_brought_back_in_two_batches(rotation: Rotation):
    """SPY at 95.5% is sold down to 90%, and a price move does not sell it again."""
    rotation.own(spy=44, sgov=5, cash='389')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SPY, 3)]
    rotation.fill(MONDAY)

    dearer = PRICES | {SPY: Decimal('470.00')}
    rotation.market(MONDAY, above=True, prices=dearer)
    assert rotation.tick(MONDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [(SECOND, 'buy', SGOV, 14)]
    rotation.fill(TUESDAY)
    assert rotation.held() == {SPY: 41, SGOV: 19}
    rotation.scene.check_rules()


@pytest.mark.parametrize('yahoo', [(SPY, SGOV), (SPY,)])
def test_a_late_dividend_of_the_reserve_does_not_hold_the_rebalance_up(
    rotation: Rotation, yahoo: tuple[int, ...]
):
    """Yfinance lacks the event, or has no answer for SGOV; SPY is sold at once."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False, dividend=SGOV, yahoo=yahoo)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    assert 'attempt 1 of 3' in ran.output
    assert rotation.sent() == [(FIRST, 'sell', SPY, 40)]
    assert 'dividend' in rotation.scene.report(FIRST).split('## Data checks')[1]


def test_an_unanswered_step_sizes_the_reserve_at_the_higher_close(rotation: Rotation):
    """A close that is 1% too low looks like a dividend; it must not buy 1% too much."""
    rotation.own(spy=0, sgov=0, cash='19000')
    low = PRICES | {SGOV: Decimal('99.00')}
    rotation.market(FRIDAY, above=False, prices=low, dividend=SGOV, yahoo=(SPY,))

    assert rotation.tick(FRIDAY, '16:12').status == 0

    assert rotation.sent() == [(FIRST, 'buy', SGOV, 187)]


def test_a_late_dividend_of_spy_still_waits_for_its_confirmation(rotation: Rotation):
    """SPY gives the signal, so its rule stands, whatever yfinance says of SGOV."""
    rotation.own(spy=0, sgov=187, cash='200')
    rotation.market(FRIDAY, above=True, dividend=SPY, yahoo=(SPY,))
    for clock in ('16:12', '16:42'):
        assert rotation.tick(FRIDAY, clock).status == 1
    rotation.market(FRIDAY, above=True, dividend=SPY, yahoo=(SPY,), yahoo_dividend=True)
    assert rotation.tick(FRIDAY, '17:12').output == ''

    ran = rotation.tick(MONDAY, '08:00')

    assert 'attempt 3 of 3' in ran.output
    assert ran.status == 0, ran.output
    assert rotation.sent() == [(FIRST, 'sell', SGOV, 169)]


def test_a_wrong_price_of_the_reserve_still_stops_the_run(rotation: Rotation):
    """Only dividends are set aside: shares are counted with the price."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    path = rotation.scene.sim / YAHOO
    answer = json.loads(path.read_text())
    answer['SGOV']['closes'][str(FRIDAY)] = '101'
    path.write_text(json.dumps(answer))

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 1
    assert 'a data check failed' in ran.last_line
    assert rotation.sent() == []


def test_a_holding_outside_the_configuration_stops_the_run(rotation: Rotation):
    """The program neither sells it nor plans around it."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.scene.hold(QQQ, 3, eastern(FRIDAY, '10:01'))
    rotation.market(FRIDAY, above=False)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 1
    assert f'instrument {QQQ} is held or on order' in ran.last_line
    assert rotation.sent() == []


def test_a_missed_weekly_check_has_no_follow_up(rotation: Rotation):
    """O6 stands: a week whose batch was never sent is skipped, not caught up."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    rotation.scene.control(start_fails=True)
    assert rotation.tick(FRIDAY, '16:12').status == 1
    rotation.scene.control()
    rotation.market(MONDAY, above=False)

    ran = rotation.tick(MONDAY, '16:12')

    assert 'no batch is prepared' in ran.last_line
    assert rotation.sent() == []


def test_a_follow_up_that_failed_is_tried_on_the_next_day(rotation: Rotation):
    """A node that does not start on Monday leaves the buy for Tuesday."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    rotation.scene.control(start_fails=True)
    assert rotation.tick(MONDAY, '16:12').status == 1
    rotation.scene.control()

    rotation.market(TUESDAY, above=False)
    assert rotation.tick(TUESDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [(THIRD, 'buy', SGOV, 170)]


def test_a_manual_batch_ends_the_follow_up(rotation: Rotation):
    """Also when that batch sold: the rule waits for its next weekly check."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    rotation.scene.set_clock(eastern(MONDAY, '16:12'))
    manual = rotation.scene.approve(SECOND, 'run', '--manual-target', f'{SGOV}=10')
    assert manual.status == 0, manual.output
    rotation.fill(TUESDAY)
    rotation.market(TUESDAY, above=False)

    ran = rotation.tick(TUESDAY, '16:12')

    assert 'no batch is prepared' in ran.last_line
    assert len(rotation.sent()) == 2


@pytest.mark.parametrize(
    ('above', 'first', 'second'),
    [
        (False, (FIRST, 'sell', SPY, 1), (SECOND, 'buy', SGOV, 197)),
        (True, (FIRST, 'buy', SPY, 40), (FIRST, 'buy', SGOV, 19)),
    ],
)
def test_the_switch_from_the_present_paper_account(
    rotation: Rotation, *, above: bool, first: tuple[Any, ...], second: tuple[Any, ...]
):
    """One share of SPY and far more cash than the cap: the first batches."""
    rotation.own(spy=1, sgov=0, cash='1000000')
    rotation.market(FRIDAY, above=above)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent()[0] == first
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=above)
    assert rotation.tick(MONDAY, '16:12').status == 0
    assert rotation.sent()[1] == second
    assert len(rotation.sent()) == 2


def test_a_reserve_configured_after_the_weekly_sell_is_bought_the_same_week(
    rotation: Rotation,
):
    """The old rule went to cash; the follow-up finds that sell and buys SGOV."""
    config = rotation.scene.config
    with_reserve = config.read_text(encoding='utf-8')
    config.write_text(with_reserve.replace(RESERVE, '[capital]'), encoding='utf-8')
    rotation.own(spy=1, sgov=0, cash='1000000')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    config.write_text(with_reserve, encoding='utf-8')
    rotation.market(MONDAY, above=False)

    assert rotation.tick(MONDAY, '16:12').status == 0

    assert rotation.sent() == [(FIRST, 'sell', SPY, 1), (SECOND, 'buy', SGOV, 197)]


@pytest.mark.parametrize(
    ('shares', 'orders'), [(40, []), (39, [(FIRST, 'sell', SPY, 1)])]
)
def test_a_manual_target_leaves_the_other_holding_alone(
    rotation: Rotation, shares: int, orders: list[tuple[str, str, int, int]]
):
    """One target can be named, and the rule holds two instruments."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    rotation.scene.set_clock(eastern(FRIDAY, '16:12'))

    ran = rotation.scene.approve(FIRST, 'run', '--manual-target', f'{SPY}={shares}')

    assert ran.status == 0, ran.output
    assert rotation.sent() == orders
