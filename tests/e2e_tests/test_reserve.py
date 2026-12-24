"""The rule with a reserve instrument, tick by tick (design section 4.2).

The rule holds 90% SPY and 9% SGOV, or 99% SGOV, and never sells and buys
in one batch. The week: evaluation on Friday 2026-12-04, fill on Monday
2026-12-07, and a follow-up batch evaluated on Monday that fills on Tuesday.
The account is smaller than the capital cap, so its cash is what binds.
"""

import contextlib
import dataclasses
import io
import json
import sqlite3
from collections import Counter
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
lazy from collections.abc import Callable

import pytest

from quant_trading.broker.port import BrokerOrder
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState
from quant_trading.run.schedule import exchange_sessions
from tests.e2e_tests import command
from tests.e2e_tests.scenario import (
    ACCOUNT,
    FIRST_BAR,
    HOURS,
    QQQ,
    SPY,
    WINDOW,
    Ran,
    Scene,
    eastern,
    rising,
)
from tests.e2e_tests.sim import (
    YAHOO,
    ScenarioSubmitter,
    run_auction,
    sent_orders,
)
lazy from tests.simulation.broker import SimulatedIb

if TYPE_CHECKING:
    from pathlib import Path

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
hold_reserve_weight = "0.09"
out_reserve_weight = "0.99"
band = "0.05"

[capital]"""
INSTRUMENT = f"""\
[[instruments]]
contract_id = {SGOV}
yahoo_symbol = "SGOV"
nautilus_instrument = "SGOV.ARCA"

[strategy]"""


def run_with(
    scene: Scene,
    happenings: dict[tuple[str, int], Callable[[], None]],
    *arguments: str,
    answers: str = '',
    seen: Counter[str] | None = None,
) -> Ran:
    """Run a command in this process and let things happen before reads of IB.

    `seen` counts the reads, by the name the simulated IB has for them.
    """
    reads: Counter[str] = Counter() if seen is None else seen
    real = command.EndingBroker._state
    shown = io.StringIO()

    def state(broker: command.EndingBroker, read: str) -> SimulatedIb:
        reads[read] += 1
        happening = happenings.get((read, reads[read]))
        if happening is not None:
            happening()
        return real(broker, read)

    with (
        contextlib.redirect_stdout(shown),
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(command.EndingBroker, '_state', state)
        patch.setattr('sys.stdin', io.StringIO(answers))
        status = command.run(
            [
                str(scene.sim),
                *(arguments or ('scheduled',)),
                '--config',
                str(scene.config),
            ]
        )
    return Ran(status, shown.getvalue())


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

    def configure(self, old: str, new: str) -> None:
        """Change the configuration file between two runs."""
        path = self.scene.config
        text = path.read_text(encoding='utf-8')
        assert text.count(old) == 1, old
        path.write_text(text.replace(old, new), encoding='utf-8')

    def reprice(
        self, contract_id: int, days: list[date], price: str, series: Series
    ) -> None:
        """Change what IB says one series closed at on some days."""
        state, value = self.scene.ib, Decimal(price)
        state.bars[contract_id, series] = [
            Bar(bar.day, value, value, value, value) if bar.day in days else bar
            for bar in state.bars[contract_id, series]
        ]
        self.scene.change_ib(state)

    def answer(self, symbol: str, day: date, close: str | None) -> None:
        """Change one close of yfinance's answer, or take it out."""
        path = self.scene.sim / YAHOO
        answer = json.loads(path.read_text())
        if close is None:
            del answer[symbol]['closes'][str(day)]
        else:
            answer[symbol]['closes'][str(day)] = close
        path.write_text(json.dumps(answer))

    def sql(self, statement: str, *values: object) -> None:
        """Damage the ledger as no command of the program would."""
        database = sqlite3.connect(self.scene.folder / 'state' / 'ledger.sqlite')
        with database:
            database.execute(statement, values)
        database.close()

    def place(
        self, contract_id: int, side: Side, shares: int, *, name: str = 'other'
    ) -> None:
        """List an open order the program did not send."""
        state = self.scene.ib
        state.open_orders.append(
            BrokerOrder(
                order_ref=name,
                perm_id=1234,
                order_id=77,
                client_id=5,
                contract_id=contract_id,
                side=side,
                quantity=shares,
                order_type='LMT',
                time_in_force='DAY',
                status='Submitted',
                filled_quantity=0,
            )
        )
        self.scene.change_ib(state)

    def tick(self, day: date, clock: str) -> Ran:
        """Run one tick at a time of a day, in this process.

        `test_scheduled.py` and `test_schedule_state.py` start ticks as launchd does.
        """
        return self.tick_with(day, clock, {})

    def tick_with(
        self,
        day: date,
        clock: str,
        happenings: dict[tuple[str, int], Callable[[], None]],
    ) -> Ran:
        """Run one tick in this process; things happen right before reads of IB.

        A happening is named after the read and how many of its kind the run
        has made by then, that one included.
        """
        self.scene.set_clock(eastern(day, clock))
        return run_with(self.scene, happenings)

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
    """Nothing is to be sold, so nothing waits; the dividends still owed are not spent."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=True, accrued='60')

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    assert rotation.sent() == [(FIRST, 'buy', SPY, 39), (FIRST, 'buy', SGOV, 17)]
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
    assert (
        f'Finishes batch {FIRST}, with the signal of batch {FIRST}'
        in rotation.scene.report(SECOND)
    )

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
    assert rotation.sent() == [(FIRST, 'sell', SGOV, 171)]

    rotation.fill(MONDAY)
    dearer = PRICES | {SPY: Decimal('440.00')}
    rotation.market(MONDAY, above=True, prices=dearer, accrued='65')
    ran = rotation.tick(MONDAY, '16:12')
    assert ran.status == 0, ran.output
    assert rotation.sent()[1:] == [(SECOND, 'buy', SPY, 38)]

    rotation.fill(TUESDAY, prices=dearer)
    assert rotation.held() == {SPY: 38, SGOV: 16}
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
    """SPY at 95.5% is sold down to 90%, and SGOV is bought up to 9%."""
    rotation.own(spy=44, sgov=5, cash='389')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SPY, 3)]
    rotation.fill(MONDAY)

    rotation.market(MONDAY, above=True)
    assert rotation.tick(MONDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [(SECOND, 'buy', SGOV, 12)]
    rotation.fill(TUESDAY)
    assert rotation.held() == {SPY: 41, SGOV: 17}
    rotation.scene.check_rules()


# The capital still holds when the follow-up buys.


def test_a_price_move_before_the_follow_up_does_not_exceed_the_capital(
    rotation: Rotation,
):
    """SPY alone is worth 19,270 of 20,000 by then, so SGOV gets nothing."""
    rotation.own(spy=44, sgov=5, cash='389')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    dearer = PRICES | {SPY: Decimal('470.00')}
    rotation.market(MONDAY, above=True, prices=dearer)

    ran = rotation.tick(MONDAY, '16:12')

    assert ran.last_line.startswith(f'nothing to do: batch {SECOND}'), ran.output
    assert len(rotation.sent()) == 1
    rotation.market(TUESDAY, above=True, prices=dearer)
    assert 'no batch is prepared' in rotation.tick(TUESDAY, '16:12').last_line


def test_a_cap_lowered_before_the_follow_up_binds_its_buys(rotation: Rotation):
    """1,600 of SGOV stays, so 3,350 of the 4,950 to invest is left for SPY."""
    rotation.own(spy=0, sgov=187, cash='200')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.configure('cap = "20000"', 'cap = "5000"')
    rotation.market(MONDAY, above=True)

    assert rotation.tick(MONDAY, '16:12').status == 0

    assert rotation.sent()[1:] == [(SECOND, 'buy', SPY, 7)]


def test_what_is_too_small_to_sell_still_uses_the_capital(rotation: Rotation):
    """Nine of 26 SGOV should go and are worth less than the minimum: they stay.

    39 SPY fit beside 2,600 of SGOV; 41 would fit beside the 1,700 aimed at.
    """
    rotation.configure('minimum_trade_value = "100"', 'minimum_trade_value = "1000"')
    rotation.own(spy=0, sgov=197, cash='50000')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 171})
    rotation.market(MONDAY, above=True)

    assert rotation.tick(MONDAY, '16:12').status == 0

    assert rotation.sent()[1:] == [(SECOND, 'buy', SPY, 39)]


def test_a_weekly_check_counts_what_is_too_small_to_sell(rotation: Rotation):
    """The same at the weekly check itself."""
    rotation.configure('minimum_trade_value = "100"', 'minimum_trade_value = "1000"')
    rotation.own(spy=0, sgov=26, cash='50000')
    rotation.market(FRIDAY, above=True)

    assert rotation.tick(FRIDAY, '16:12').status == 0

    assert rotation.sent() == [(FIRST, 'buy', SPY, 39)]


def test_a_partial_sell_of_the_old_rule_is_not_followed_up(rotation: Rotation):
    """It kept the whole capital in SPY; the next weekly check makes room for SGOV."""
    rotation.configure(RESERVE, '[capital]')
    rotation.own(spy=47, sgov=0, cash='50000')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SPY, 1)]
    rotation.fill(MONDAY)
    rotation.configure('[capital]', RESERVE)
    rotation.market(MONDAY, above=True)

    assert 'no batch is prepared' in rotation.tick(MONDAY, '16:12').last_line

    rotation.market(NEXT_FRIDAY, above=True)
    for kind in (Series.TRADES, Series.ADJUSTED_LAST):
        rotation.reprice(SPY, [NEXT_FRIDAY], '431', kind)
    rotation.answer('SPY', NEXT_FRIDAY, '431')
    assert rotation.tick(NEXT_FRIDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [('qt-paper-20261211-1', 'sell', SPY, 5)]


# The follow-up keeps the decision of the weekly check.


def test_a_revised_weekly_close_does_not_change_the_rotation(rotation: Rotation):
    """Friday's close is corrected to the other side of its average after the sell."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    for kind in (Series.TRADES, Series.ADJUSTED_LAST):
        rotation.reprice(SPY, [FRIDAY], '432', kind)
    rotation.answer('SPY', FRIDAY, '432')

    assert rotation.tick(MONDAY, '16:12').status == 0

    assert rotation.sent()[1:] == [(SECOND, 'buy', SGOV, 170)]
    assert f'Close of {FRIDAY}: 430.000000' in rotation.scene.report(SECOND)


def test_a_weekly_decision_that_cannot_be_read_back_stops_the_follow_up(
    rotation: Rotation,
):
    """The snapshot the signal came from is gone."""
    rotation.own(spy=0, sgov=187, cash='200')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    for path in (rotation.scene.folder / 'state' / 'snapshots').glob('*.parquet'):
        path.unlink()
    rotation.market(MONDAY, above=True)

    ran = rotation.tick(MONDAY, '16:12')

    assert ran.status == 1
    assert FIRST in ran.last_line
    assert len(rotation.sent()) == 1


@pytest.mark.parametrize(
    ('old', 'new'),
    [
        ('hold_weight = "0.90"', 'hold_weight = "0.10"'),
        ('band = "0.05"', 'band = "0.06"'),
        (f'window = {WINDOW}', 'window = 4'),
        ('minimum_trade_value = "100"', 'minimum_trade_value = "101"'),
    ],
)
def test_a_changed_configuration_ends_the_rotation(
    rotation: Rotation, old: str, new: str
):
    """What is left is neither sold by the old weights nor bought by the new ones."""
    rotation.own(spy=0, sgov=187, cash='200')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 100})
    rotation.configure('version = 1', 'version = 2')
    rotation.configure(old, new)

    for day in (MONDAY, TUESDAY):
        rotation.market(day, above=True)
        ran = rotation.tick(day, '16:12')
        assert ran.status == 1
        assert ('configuration has changed' in ran.output) is (day == MONDAY)

    assert len(rotation.sent()) == 1
    assert rotation.scene.report(FIRST).count('## Needs the owner') == 1
    # The next weekly check decides by the new file.
    rotation.market(NEXT_FRIDAY, above=True)
    for kind in (Series.TRADES, Series.ADJUSTED_LAST):
        rotation.reprice(SPY, [NEXT_FRIDAY], '431', kind)
    rotation.answer('SPY', NEXT_FRIDAY, '431')
    ran = rotation.tick(NEXT_FRIDAY, '16:12')
    assert ran.status == 0, ran.output
    assert rotation.sent()[-1][0] == 'qt-paper-20261211-1'


@pytest.mark.parametrize('missing', [SPY, SGOV, None])
def test_a_rotation_without_all_its_targets_is_not_continued(
    rotation: Rotation, missing: int | None
):
    """A target that is not on record is not a target of zero."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 15})
    database = sqlite3.connect(rotation.scene.folder / 'state' / 'ledger.sqlite')
    with database:
        database.execute(
            'DELETE FROM target WHERE contract_id = coalesce(?, contract_id)',
            (missing,),
        )
    database.close()
    rotation.market(MONDAY, above=False)

    ran = rotation.tick(MONDAY, '16:12')

    assert ran.status == 1
    assert 'targets on record' in ran.output
    assert len(rotation.sent()) == 1


def test_a_new_weekly_check_replaces_an_unfinished_rotation(rotation: Rotation):
    """Half of SPY was sold when the days after were missed; now the signal is hold."""
    rotation.own(spy=40, sgov=17, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 15})
    rotation.market(NEXT_FRIDAY, above=False, prices=PRICES | {SPY: Decimal(450)})
    for day in (MONDAY, TUESDAY, WEDNESDAY, THURSDAY):
        rotation.answer('SPY', day, '440')
    for kind in (Series.TRADES, Series.ADJUSTED_LAST):
        rotation.reprice(SPY, [MONDAY, TUESDAY, WEDNESDAY, THURSDAY], '440', kind)

    ran = rotation.tick(NEXT_FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    batch = 'qt-paper-20261211-1'
    assert rotation.sent()[1:] == [(batch, 'buy', SPY, 13)]


# Orders and trades from outside the rotation.


def test_an_order_of_another_origin_holds_the_follow_up_back(rotation: Rotation):
    """A separate sell of the rest is working; SGOV must not be bought to offset it."""
    rotation.own(spy=0, sgov=197, cash='50000')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SGOV, 180)]
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=True)
    rotation.place(SGOV, Side.SELL, 17)

    ran = rotation.tick(MONDAY, '16:12')

    assert ran.status == 1
    assert 'did not send' in ran.last_line
    assert len(rotation.sent()) == 1

    run_auction(
        rotation.scene.sim,
        at=eastern(TUESDAY, '09:30'),
        price=PRICES,
        fills={'other': 0},
    )
    rotation.market(TUESDAY, above=True)
    assert rotation.tick(TUESDAY, '16:12').status == 0
    assert rotation.sent()[1:] == [(THIRD, 'buy', SPY, 41)]


@pytest.mark.parametrize(
    ('contract', 'side', 'shares'),
    [
        (SPY, Side.SELL, 41),
        (SGOV, Side.SELL, 17),
        (SPY, Side.BUY, 1),
        (QQQ, Side.BUY, 1),
    ],
)
def test_a_weekly_check_sends_nothing_beside_an_order_of_another_origin(
    rotation: Rotation, contract: int, side: Side, shares: int
):
    """An order the program did not send could fill or not; either way is guessing."""
    rotation.own(spy=41, sgov=17, cash='50000')
    rotation.market(FRIDAY, above=False)
    rotation.place(contract, side, shares)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 1
    assert 'did not send' in ran.last_line
    assert rotation.sent() == []
    ((path),) = (rotation.scene.folder / 'state' / 'reports').glob('run-*.md')
    assert 'did not send' in path.read_text(encoding='utf-8')
    assert rotation.states(FRIDAY) == []


@pytest.mark.parametrize('change', ['order', 'order that has filled', 'position'])
def test_what_happens_outside_before_the_sending_stops_the_batch(
    rotation: Rotation, change: str
):
    """The account is read again after the approval, also where no order would change."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=False)
    rotation.scene.set_clock(eastern(FRIDAY, '16:12'))
    waiting = rotation.scene.start_until_asked('run')
    if change == 'order':
        rotation.place(SPY, Side.BUY, 1)
    elif change == 'order that has filled':
        # IB still lists it, and shows its position a moment later.
        rotation.place(SPY, Side.BUY, 1)
        state = rotation.scene.ib
        state.open_orders[-1] = dataclasses.replace(
            state.open_orders[-1], filled_quantity=1
        )
        rotation.scene.change_ib(state)
    else:
        state = rotation.scene.ib
        state.positions[SPY] = 1
        rotation.scene.change_ib(state)

    ran = rotation.scene.answer(waiting, f'{FIRST}\n')

    assert ran.status == 1
    assert rotation.sent() == []
    assert rotation.states(FRIDAY) == [BatchState.STOPPED]
    assert '## Stopped' in rotation.scene.report(FIRST)


def test_a_position_the_ledger_cannot_explain_is_named_in_a_report(rotation: Rotation):
    """The run stops on the difference, as every run does, and leaves the reason."""
    rotation.own(spy=40, sgov=18, cash='100')
    state = rotation.scene.ib
    state.positions[SGOV] = 11
    rotation.scene.change_ib(state)
    rotation.market(FRIDAY, above=False)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 1
    ((path),) = (rotation.scene.folder / 'state' / 'reports').glob('run-*.md')
    assert 'IB holds 11' in path.read_text(encoding='utf-8')
    assert rotation.sent() == []


def test_a_trade_recorded_by_the_owner_ends_the_follow_up(rotation: Rotation):
    """The rest of SGOV was sold by hand; it is not bought back."""
    rotation.own(spy=0, sgov=187, cash='200')
    rotation.market(FRIDAY, above=True)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=True)
    rotation.scene.set_clock(eastern(MONDAY, '16:00'))
    state = rotation.scene.ib
    state.positions[SGOV] = 0
    state.summary = dataclasses.replace(
        state.summary, total_cash=state.summary.total_cash + 1600
    )
    rotation.scene.change_ib(state)
    adjusted = rotation.scene.run(
        'adjust',
        *('--kind', 'sold by hand', '--evidence', 'invented'),
        *('--change', f'{SGOV}=-16'),
        answers='adjust\n',
    )
    assert adjusted.status == 0, adjusted.output

    assert 'no batch is prepared' in rotation.tick(MONDAY, '16:12').last_line
    assert len(rotation.sent()) == 1


# Buys that did not fill.


@pytest.mark.parametrize('how', ['denied', 'expired'])
def test_a_buy_that_did_not_happen_is_prepared_again_the_next_day(
    rotation: Rotation, how: str
):
    """Nothing was bought and IB or the node said so, so nothing can be bought twice."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    rotation.scene.control(**({'answer': 'deny'} if how == 'denied' else {}))
    rotation.tick(MONDAY, '16:12')
    rotation.scene.control()
    rotation.fill(TUESDAY, fills={f'{SECOND}-1': 0})
    rotation.market(TUESDAY, above=False)

    assert rotation.tick(TUESDAY, '16:12').status == 0

    assert rotation.sent()[-1] == (THIRD, 'buy', SGOV, 170)


def test_a_buy_that_filled_in_part_is_continued_with_the_rest(rotation: Rotation):
    """100 of 170 arrived; the other 70 follow, not what a new price would give."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    assert rotation.tick(MONDAY, '16:12').status == 0
    rotation.fill(TUESDAY, fills={f'{SECOND}-1': 100})
    cheaper = PRICES | {SGOV: Decimal('95.00')}
    rotation.market(TUESDAY, above=False, prices=cheaper)

    assert rotation.tick(TUESDAY, '16:12').status == 0

    assert rotation.sent()[2:] == [(THIRD, 'buy', SGOV, 70)]


def test_buys_that_fail_on_three_sessions_are_left_to_the_owner(rotation: Rotation):
    """Tuesday, Wednesday and Thursday buy nothing; Thursday's run asks for help."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    for day, following in (
        (MONDAY, TUESDAY),
        (TUESDAY, WEDNESDAY),
        (WEDNESDAY, THURSDAY),
    ):
        rotation.market(day, above=False)
        assert rotation.tick(day, '16:12').status == 0
        rotation.fill(following, fills={f'qt-paper-{day:%Y%m%d}-1-1': 0})
    assert len(rotation.sent()) == 4
    rotation.market(THURSDAY, above=False)

    for clock in ('16:12', '16:42'):
        ran = rotation.tick(THURSDAY, clock)
        assert ran.status == 1
        assert 'has ended' in ran.last_line

    assert len(rotation.sent()) == 4
    report = rotation.scene.report('qt-paper-20261209-1')
    assert report.count('## Needs the owner') == 1

    rotation.market(NEXT_FRIDAY, above=False)
    assert rotation.tick(NEXT_FRIDAY, '16:12').status == 0
    assert rotation.sent()[4:] == [('qt-paper-20261211-1', 'buy', SGOV, 170)]


def test_the_third_failed_buy_is_reported_when_it_is_settled(rotation: Rotation):
    """It fails on the Friday, and that evening's weekly check asks nobody about it."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 15})
    rotation.market(MONDAY, above=False)
    assert rotation.tick(MONDAY, '16:12').status == 0
    rotation.fill(TUESDAY)
    for day, following in ((TUESDAY, WEDNESDAY), (WEDNESDAY, THURSDAY)):
        rotation.market(day, above=False)
        assert rotation.tick(day, '16:12').status == 0
        rotation.fill(following, fills={f'qt-paper-{day:%Y%m%d}-1-1': 0})
    rotation.market(THURSDAY, above=False)
    assert rotation.tick(THURSDAY, '16:12').status == 0
    last = 'qt-paper-20261210-1'
    run_auction(
        rotation.scene.sim,
        at=eastern(NEXT_FRIDAY, '09:30'),
        price=PRICES,
        fills={f'{last}-1': 0},
    )

    settled = rotation.tick(NEXT_FRIDAY, '09:41')

    assert settled.status == 0, settled.output
    assert 'needs the owner: the buys' in settled.output
    assert rotation.scene.report(last).count('## Needs the owner') == 1
    # A new weekly check still decides afresh.
    rotation.market(NEXT_FRIDAY, above=False)
    assert rotation.tick(NEXT_FRIDAY, '16:12').status == 0
    assert rotation.sent()[-1] == ('qt-paper-20261211-1', 'buy', SGOV, 170)
    assert rotation.scene.report(last).count('## Needs the owner') == 1


def test_a_buy_whose_fate_is_unknown_is_never_sent_again(rotation: Rotation):
    """No answer and nothing at IB: the account stays blocked for the owner."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    rotation.scene.control(answer='no_answer_lost')
    assert rotation.tick(MONDAY, '16:12').status == 1
    rotation.scene.control()
    rotation.market(TUESDAY, above=False)

    ran = rotation.tick(TUESDAY, '16:12')

    assert ran.status == 1
    assert 'stopped' in ran.last_line
    assert rotation.states(TUESDAY) == []
    assert len(rotation.sent()) == 1


# A price of the reserve that nobody confirms.


@pytest.mark.parametrize('answered', [True, False])
def test_a_reserve_price_that_fell_unconfirmed_buys_no_more_shares(
    rotation: Rotation, *, answered: bool
):
    """TRADES shows 97 for two days; yfinance has 100 for the second, or no answer."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(TUESDAY, above=False, yahoo=(SPY, SGOV) if answered else (SPY,))
    rotation.reprice(SGOV, [MONDAY, TUESDAY], '97', Series.TRADES)
    if answered:
        rotation.answer('SGOV', MONDAY, None)

    ran = rotation.tick(TUESDAY, '16:12')

    if answered:
        assert ran.status == 1
        assert 'a data check failed' in ran.last_line
        assert len(rotation.sent()) == 1
        return
    assert ran.status == 0, ran.output
    ((_, side, contract, shares),) = rotation.sent()[1:]
    assert (side, contract) == ('buy', SGOV)
    assert shares <= 170


@pytest.mark.parametrize('anchored', [False, True])
@pytest.mark.parametrize('days', [1, 20, 21, 40])
def test_an_unconfirmed_fall_of_the_reserve_never_buys_more_however_old(
    rotation: Rotation, days: int, *, anchored: bool
):
    """TRADES is 3% too low for that many sessions, and yfinance does not answer.

    ADJUSTED_LAST still ends at the right price, or, as IB anchors it, at the
    last TRADES close with the history before it scaled down.
    """
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=False, yahoo=(SPY,))
    low = [bar.day for bar in rotation.scene.ib.bars[SGOV, Series.TRADES]][-days:]
    rotation.reprice(SGOV, low, '97', Series.TRADES)
    if anchored:
        every = [bar.day for bar in rotation.scene.ib.bars[SGOV, Series.TRADES]]
        rotation.reprice(SGOV, every, '97', Series.ADJUSTED_LAST)

    assert rotation.tick(FRIDAY, '16:12').status == 0

    assert rotation.sent() == [(FIRST, 'buy', SGOV, 187)]


# Taking the reserve out again.


def test_the_reserve_is_taken_out_once_nothing_of_it_is_held(rotation: Rotation):
    """Sold by a manual batch and settled; then both entries go, and SPY's rule is back."""
    rotation.own(spy=40, sgov=18, cash='2000')
    rotation.market(FRIDAY, above=False)
    rotation.scene.set_clock(eastern(FRIDAY, '16:12'))
    sold = rotation.scene.approve(FIRST, 'run', '--manual-target', f'{SGOV}=0')
    assert sold.status == 0, sold.output
    rotation.fill(MONDAY)
    assert rotation.held() == {SPY: 40}
    rotation.configure(RESERVE, '[capital]')
    rotation.configure(INSTRUMENT, '[strategy]')
    # Its data is not asked for any more, so a missing answer cannot matter.
    rotation.market(NEXT_FRIDAY, above=False, dividend=SGOV, yahoo=(SPY,))

    ran = rotation.tick(NEXT_FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    assert rotation.sent()[1:] == [('qt-paper-20261211-1', 'sell', SPY, 40)]


def test_removing_only_the_table_lets_the_reserve_hold_spy_up(rotation: Rotation):
    """Why the order matters: a listed instrument is checked in full, held or not.

    The schedule then waits for that dividend all evening, as for any instrument.
    """
    rotation.own(spy=40, sgov=0, cash='2000')
    rotation.market(FRIDAY, above=False, dividend=SGOV)
    rotation.configure(RESERVE, '[capital]')
    assert 'a data check failed' in rotation.tick(FRIDAY, '16:12').output

    rotation.configure(INSTRUMENT, '[strategy]')
    assert rotation.tick(FRIDAY, '16:42').status == 1
    assert rotation.sent() == []

    assert rotation.scene.approve(FIRST, 'run').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SPY, 40)]


def test_a_dividend_the_schedule_awaits_is_dropped_for_the_reserve_only(
    rotation: Rotation,
):
    """The table comes back after a failed attempt; SGOV's event no longer matters."""
    rotation.own(spy=40, sgov=0, cash='2000')
    rotation.market(FRIDAY, above=False, dividend=SGOV)
    rotation.configure(RESERVE, '[capital]')
    assert 'a data check failed' in rotation.tick(FRIDAY, '16:12').output
    rotation.configure('[capital]', RESERVE)

    assert rotation.tick(FRIDAY, '16:42').status == 0
    assert rotation.sent() == [(FIRST, 'sell', SPY, 40)]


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
    assert rotation.sent() == [(FIRST, 'sell', SGOV, 171)]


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


@pytest.mark.parametrize('filled', [8, 0])
def test_a_manual_batch_ends_the_follow_up(rotation: Rotation, filled: int):
    """Filled or not: the rule neither goes on nor repeats what the owner ordered."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    rotation.scene.set_clock(eastern(MONDAY, '16:12'))
    manual = rotation.scene.approve(SECOND, 'run', '--manual-target', f'{SGOV}=10')
    assert manual.status == 0, manual.output
    rotation.fill(TUESDAY, fills={f'{SECOND}-1': filled})
    rotation.market(TUESDAY, above=False)

    ran = rotation.tick(TUESDAY, '16:12')

    assert 'no batch is prepared' in ran.last_line
    assert len(rotation.sent()) == 2


@pytest.mark.parametrize(
    ('above', 'first', 'second'),
    [
        (False, (FIRST, 'sell', SPY, 1), (SECOND, 'buy', SGOV, 197)),
        (True, (FIRST, 'buy', SPY, 40), (FIRST, 'buy', SGOV, 17)),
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


def test_a_reserve_configured_during_the_week_waits_for_the_weekly_check(
    rotation: Rotation,
):
    """The old rule's sell is not the new rule's decision, whatever it left over."""
    rotation.configure(RESERVE, '[capital]')
    rotation.own(spy=1, sgov=0, cash='1000000')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.configure('[capital]', RESERVE)
    rotation.market(MONDAY, above=False)

    idle = rotation.tick(MONDAY, '16:12')

    assert 'no batch is prepared' in idle.last_line
    rotation.market(NEXT_FRIDAY, above=False)
    assert rotation.tick(NEXT_FRIDAY, '16:12').status == 0
    assert rotation.sent() == [
        (FIRST, 'sell', SPY, 1),
        ('qt-paper-20261211-1', 'buy', SGOV, 197),
    ]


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


# What happens while a run is under way.


@pytest.mark.parametrize(
    ('read', 'count'),
    [('daily_bars', 1), ('daily_bars', 4), ('positions', 2), ('positions', 3)],
)
@pytest.mark.parametrize('shares', [10, -40])
def test_a_trade_of_others_during_a_run_stops_it(
    rotation: Rotation, read: str, count: int, shares: int
):
    """It is complete, so no order shows it; the ledger does not know the shares."""
    rotation.own(spy=40, sgov=0, cash='50000')
    rotation.market(FRIDAY, above=False)

    def trade() -> None:
        state = rotation.scene.ib
        state.positions[SPY] += shares
        rotation.scene.change_ib(state)

    ran = rotation.tick_with(FRIDAY, '16:12', {(read, count): trade})

    assert ran.status == 1
    assert 'ledger' in ran.last_line
    assert rotation.sent() == []


# Prices that contradict each other.


@pytest.mark.parametrize(
    ('adjusted', 'theirs', 'shares'),
    [('100.09', '99.91', 196), ('100.05', '100.00', 197), ('100.00', '100.09', 197)],
)
def test_the_whole_spread_of_the_prices_decides_whether_they_agree(
    rotation: Rotation, adjusted: str, theirs: str, shares: int
):
    """Each is within 0.1% of TRADES, but the first two are 0.18% apart."""
    rotation.own(spy=0, sgov=0, cash='20000')
    rotation.market(FRIDAY, above=False)
    rotation.reprice(SGOV, [FRIDAY], adjusted, Series.ADJUSTED_LAST)
    rotation.answer('SGOV', FRIDAY, theirs)

    assert rotation.tick(FRIDAY, '16:12').status == 0

    assert rotation.sent() == [(FIRST, 'buy', SGOV, shares)]


def test_an_old_high_of_the_reserve_sells_nothing(rotation: Rotation):
    """It only bounds buys: 86% and 14% are within the band at today's prices."""
    rotation.own(spy=40, sgov=28, cash='10000')
    rotation.market(FRIDAY, above=True, yahoo=(SPY,))
    old = rotation.scene.ib.bars[SGOV, Series.TRADES][10].day
    for kind in (Series.TRADES, Series.ADJUSTED_LAST):
        rotation.reprice(SGOV, [old], '100.50', kind)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.last_line.startswith('nothing to do'), ran.output
    assert rotation.sent() == []


def test_an_old_high_of_the_reserve_does_not_enlarge_a_sell(rotation: Rotation):
    """Out of the band, SGOV is sold down to its weight at today's price."""
    rotation.own(spy=30, sgov=70, cash='10000')
    rotation.market(FRIDAY, above=True, yahoo=(SPY,))
    old = rotation.scene.ib.bars[SGOV, Series.TRADES][10].day
    for kind in (Series.TRADES, Series.ADJUSTED_LAST):
        rotation.reprice(SGOV, [old], '110', kind)

    assert rotation.tick(FRIDAY, '16:12').status == 0

    assert rotation.sent() == [(FIRST, 'sell', SGOV, 70 - 17)]


# A rotation that has ended stays ended.


@pytest.mark.parametrize('seen_by', ['run', 'settle', 'without the table'])
def test_a_rotation_ended_by_a_changed_configuration_stays_ended(
    rotation: Rotation, seen_by: str
):
    """The old file comes back; what the run said about the next weekly check holds."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    changed = {
        'run': ('band = "0.05"', 'band = "0.02"'),
        'settle': ('band = "0.05"', 'band = "0.02"'),
        'without the table': (RESERVE, '[capital]'),
    }[seen_by]
    rotation.configure(*changed)
    if seen_by == 'run':
        assert 'the next weekly check' in rotation.tick(MONDAY, '16:12').last_line
    else:
        assert 'needs the owner' in rotation.scene.run('settle').output
    rotation.configure(*reversed(changed))

    for day, clock in ((MONDAY, '16:42'), (TUESDAY, '16:12'), (THURSDAY, '16:12')):
        rotation.market(day, above=False)
        ran = rotation.tick(day, clock)
        assert ran.status == 1
        assert f'after the close of {NEXT_FRIDAY}' in ran.last_line
    assert len(rotation.sent()) == 1
    assert rotation.scene.report(FIRST).count('## Needs the owner') == 1

    rotation.market(NEXT_FRIDAY, above=False)
    assert rotation.tick(NEXT_FRIDAY, '16:12').status == 0
    assert len(rotation.sent()) == 2


def test_a_missing_target_of_a_batch_in_between_stops_the_rotation(
    rotation: Rotation,
):
    """SPY goes in three parts; the second batch has lost its target for SGOV."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 10})
    rotation.market(MONDAY, above=False)
    assert rotation.tick(MONDAY, '16:12').status == 0
    rotation.fill(TUESDAY, fills={f'{SECOND}-1': 10})
    rotation.market(TUESDAY, above=False)
    assert rotation.tick(TUESDAY, '16:12').status == 0
    rotation.fill(WEDNESDAY)
    database = sqlite3.connect(rotation.scene.folder / 'state' / 'ledger.sqlite')
    with database:
        database.execute(
            'DELETE FROM target WHERE batch_id = ? AND contract_id = ?', (SECOND, SGOV)
        )
    database.close()
    rotation.market(WEDNESDAY, above=False)

    ran = rotation.tick(WEDNESDAY, '16:12')

    assert ran.status == 1
    assert f'targets on record of batch {SECOND}' in ran.output
    assert len(rotation.sent()) == 3


@pytest.mark.parametrize(
    'after', [date(2027, 1, 3), date(2027, 1, 4), date(2027, 6, 1)]
)
@pytest.mark.parametrize('table', [True, False])
def test_the_third_failed_buy_is_reported_however_late_it_is_settled(
    rotation: Rotation, after: date, *, table: bool
):
    """The batch itself says which week it belongs to, not the clock or the file."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.scene.control(answer='deny')
    for day in (FRIDAY, MONDAY, TUESDAY):
        rotation.market(day, above=False)
        assert 'was denied' in rotation.tick(day, '16:12').output
    rotation.scene.control()
    if not table:
        rotation.configure(RESERVE, '[capital]')
        rotation.configure(INSTRUMENT, '[strategy]')
    rotation.scene.set_clock(eastern(after, '10:00'))

    outputs = [rotation.scene.run('settle').output for _ in range(3)]

    assert ['needs the owner' in output for output in outputs] == [True, False, False]
    assert rotation.scene.report(THIRD).count('## Needs the owner') == 1


# What a stop tells the operator.


def test_a_new_table_says_from_when_it_decides(rotation: Rotation):
    """The old rule had finished, so nothing is wrong and nothing happens yet."""
    rotation.configure(RESERVE, '[capital]')
    rotation.own(spy=1, sgov=0, cash='50000')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.configure('[capital]', RESERVE)
    rotation.market(MONDAY, above=False)

    ran = rotation.tick(MONDAY, '16:12')

    assert ran.status == 0
    assert f'first decides after the close of {NEXT_FRIDAY}' in ran.last_line


def test_an_order_of_others_says_what_the_operator_has_to_do(rotation: Rotation):
    """Nothing resolves itself that evening, and the text must not suggest it."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=False)
    rotation.place(QQQ, Side.BUY, 1)

    ran = rotation.tick(FRIDAY, '16:12')

    ((path),) = (rotation.scene.folder / 'state' / 'reports').glob('run-*.md')
    report = path.read_text(encoding='utf-8')
    assert 'waits' not in ran.last_line + report
    for word in ('at IB', '`settle`', '`adjust`', '`status`'):
        assert word in report


def test_a_denied_first_buy_leaves_its_outcome_and_the_way_out_in_the_report(
    rotation: Rotation,
):
    """The second order was never sent, and it blocks the account until resolved."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=True)
    rotation.scene.control(answer='deny', on_call=1)

    assert rotation.tick(FRIDAY, '16:12').status == 1

    report = rotation.scene.report(FIRST).split('## Sending')[1]
    assert '0 of 2 orders were acknowledged' in report
    assert f'{FIRST}-1: denied' in report
    assert f'{FIRST}-2: not sent' in report
    assert 'status' in report
    assert f'resolve --order {FIRST}-2' in report
    # The way out works once the session is over.
    rotation.scene.control()
    rotation.scene.set_clock(eastern(TUESDAY, '10:00'))
    assert rotation.scene.run('settle').status == 1
    resolved = rotation.scene.run(
        'resolve',
        *('--order', f'{FIRST}-2', '--state', 'expired', '--filled', '0'),
        *('--evidence', 'IB lists no such order'),
        answers=f'{FIRST}-2\n',
    )
    assert resolved.status == 0, resolved.output


# Notices, records and files that go wrong.


def failing_buys(rotation: Rotation, *, at_the_close: bool = False) -> None:
    """Buy from cash on three sessions in vain; the last one is not settled yet."""
    if at_the_close:
        rotation.configure(
            'order_type = "market"\ntime_in_force = "opening_auction"',
            'order_type = "market_on_close"\ntime_in_force = "day"',
        )
    rotation.own(spy=0, sgov=0, cash='19000')
    for day, following in ((FRIDAY, MONDAY), (MONDAY, TUESDAY), (TUESDAY, WEDNESDAY)):
        rotation.market(day, above=False)
        assert rotation.tick(day, '16:12').status == 0
        run_auction(
            rotation.scene.sim,
            at=eastern(following, '16:00' if at_the_close else '09:30'),
            price=PRICES,
            fills={f'qt-paper-{day:%Y%m%d}-1-1': 0},
        )
        if not at_the_close and following != WEDNESDAY:
            rotation.fill(following)


@pytest.mark.parametrize('at_the_close', [True, False])
def test_the_evening_that_settles_the_third_failure_says_so_once(
    rotation: Rotation, *, at_the_close: bool
):
    """One command settles and stops: the owner reads the notice once, not twice."""
    failing_buys(rotation, at_the_close=at_the_close)
    rotation.market(WEDNESDAY, above=False)

    evenings = [rotation.tick(WEDNESDAY, clock) for clock in ('16:12', '16:42')]

    assert [ran.status for ran in evenings] == [1, 1]
    for word in ('needs the owner', 'did not fill on 3 sessions'):
        assert [ran.output.count(word) for ran in evenings] == [1, 0]
    assert all(ran.last_line.startswith('stopped: ') for ran in evenings)
    assert THIRD in evenings[1].last_line
    assert rotation.scene.report(THIRD).count('## Needs the owner') == 1
    assert len(rotation.sent()) == 3


@pytest.mark.parametrize('cause', ['configuration', 'targets'])
def test_a_rotation_that_ends_says_why_once(rotation: Rotation, cause: str):
    """The same holds for the other two causes, in the run that finds them."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    rotation.market(MONDAY, above=False)
    if cause == 'configuration':
        rotation.configure('band = "0.05"', 'band = "0.02"')
    else:
        rotation.sql('DELETE FROM target WHERE contract_id = ?', SGOV)

    evenings = [rotation.tick(MONDAY, clock) for clock in ('16:12', '16:42')]

    assert [ran.status for ran in evenings] == [1, 1]
    assert [ran.output.count('needs the owner') for ran in evenings] == [1, 0]
    assert rotation.scene.report(FIRST).count('## Needs the owner') == 1


@pytest.mark.parametrize('row', ['another strategy', 'instead'])
def test_a_target_of_another_strategy_ends_the_rotation(rotation: Rotation, row: str):
    """Twenty SPY are still to be sold; a second row must not turn that into a buy."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY, fills={f'{FIRST}-1': 15})
    rotation.market(MONDAY, above=False)
    assert rotation.tick(MONDAY, '16:12').status == 0
    rotation.fill(TUESDAY, fills={f'{SECOND}-1': 5})
    if row == 'instead':
        rotation.sql(
            "UPDATE target SET strategy_id = 'other' WHERE batch_id = ? "
            'AND contract_id = ?',
            *(SECOND, SPY),
        )
    else:
        rotation.sql(
            "INSERT INTO target VALUES (?, 'other', ?, 20, '430')", SECOND, SPY
        )
    rotation.market(TUESDAY, above=False)

    ran = rotation.tick(TUESDAY, '16:12')

    assert ran.status == 1
    assert f'targets on record of batch {SECOND}' in ran.output
    assert len(rotation.sent()) == 2


@pytest.mark.parametrize(
    ('theirs', 'adjusted'),
    [
        ('100.08999633789062', '99.95'),
        ('100.09', '99.95'),
        ('100.08999633789062', '100.00'),
    ],
)
def test_a_price_with_many_places_does_not_stop_the_exit(
    rotation: Rotation, theirs: str, adjusted: str
):
    """Yfinance hands floats over; SPY is sold however many places SGOV's has."""
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    days = [bar.day for bar in rotation.scene.ib.bars[SGOV, Series.ADJUSTED_LAST]]
    rotation.reprice(SGOV, days, adjusted, Series.ADJUSTED_LAST)
    rotation.answer('SGOV', FRIDAY, theirs)

    ran = rotation.tick(FRIDAY, '16:12')

    assert ran.status == 0, ran.output
    assert rotation.sent() == [(FIRST, 'sell', SPY, 40)]


def test_a_notice_whose_report_could_not_be_written_is_written_later(
    rotation: Rotation,
):
    """The stop holds at once; the report gets its section when it can be written."""
    failing_buys(rotation)
    report = rotation.scene.folder / 'state' / 'reports' / f'{THIRD}.md'
    aside = report.with_suffix('.aside')
    report.rename(aside)
    report.mkdir()

    settled = rotation.tick(WEDNESDAY, '09:41')

    assert settled.output.count('needs the owner') == 1
    assert 'could not be written' in settled.output
    rotation.market(WEDNESDAY, above=False)
    assert rotation.tick(WEDNESDAY, '16:12').status == 1
    report.rmdir()
    aside.rename(report)
    rotation.scene.set_clock(eastern(THURSDAY, '10:00'))
    outputs = [rotation.scene.run('settle').output for _ in range(2)]
    assert not any('needs the owner' in output for output in outputs)
    assert rotation.scene.report(THIRD).count('## Needs the owner') == 1
    assert 'did not fill on 3 sessions' in rotation.scene.report(THIRD)
    assert len(rotation.sent()) == 3


def test_the_submitter_is_stopped_when_the_report_cannot_be_written(
    rotation: Rotation, monkeypatch: pytest.MonkeyPatch
):
    """A node left running would keep the one client id every command uses."""
    rotation.own(spy=0, sgov=0, cash='19000')
    rotation.market(FRIDAY, above=True)
    rotation.scene.control(answer='deny', on_call=1)
    report = rotation.scene.folder / 'state' / 'reports' / f'{FIRST}.md'
    stops: list[bool] = []
    stop = ScenarioSubmitter.stop

    def counted(submitter: ScenarioSubmitter) -> None:
        stops.append(True)
        stop(submitter)

    def spoil() -> None:
        report.rename(report.with_suffix('.aside'))
        report.mkdir()

    monkeypatch.setattr(ScenarioSubmitter, 'stop', counted)

    ran = rotation.tick_with(FRIDAY, '16:12', {('trading_hours', 1): spoil})

    assert ran.status == 1
    assert f'order {FIRST}-1 was denied' in ran.last_line
    assert 'report' in ran.last_line
    assert stops == [True]
