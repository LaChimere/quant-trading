"""The reserve rule and the paper checks together, session by session (design 7.1).

Everything goes through the commands: the ticks trade against the simulated
IB, its state becomes the daily Activity statements, `paper-backfill` imports
them and `paper-readiness` judges. Seven weeks from Friday 2026-10-30, with
Thanksgiving. The prices are invented.
"""

import dataclasses
import io
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch
lazy from collections.abc import Callable
lazy from pathlib import Path

import pytest

from quant_trading.broker.flex import FlexError
from quant_trading.data.snapshots import Bar, Series
from quant_trading.ledger.store import ORIGINAL_SCHEMA, Ledger
from quant_trading.orders.planning import Side
from quant_trading.run import config, paper
from quant_trading.run.cli import main
from quant_trading.run.schedule import Session, exchange_sessions
from tests.e2e_tests.scenario import ACCOUNT, FIRST_BAR, SPY, WINDOW, Ran
from tests.e2e_tests.sim import YAHOO, run_auction, sent_orders
from tests.e2e_tests.test_reserve import SGOV, Rotation, run_with
from tests.simulation.broker import HoursText
lazy from quant_trading.broker.port import BrokerExecution

START, END = date(2026, 10, 30), date(2026, 12, 18)
CASH = Decimal(50_000)
CAP = Decimal(20_000)


def weeks(*signals: str) -> dict[date, str]:
    """Name what SPY does in each week from the one that ends on the start day."""
    days = [session.day for session in exchange_sessions(START, END)]
    ends = [
        day
        for day in days
        if day == END
        or days[days.index(day) + 1].isocalendar()[:2] != day.isocalendar()[:2]
    ]
    return dict(zip(ends, signals, strict=True))


@dataclass
class Months:
    """Seven weeks of the scheduled rule on one simulated paper account."""

    rotation: Rotation
    moves: dict[date, str]
    """Per weekly evaluation day, what SPY did in the week up to it."""
    sessions: list[Session] = field(init=False)
    spy: dict[date, Decimal] = field(init=False)
    sgov: dict[date, Decimal] = field(init=False)
    statements: list[str] = field(default_factory=list[str])
    events: dict[str, Decimal] = field(default_factory=dict[str, Decimal])
    closing: Decimal = CASH
    """The net value on the last statement."""
    asleep: set[date] = field(default_factory=set[date])
    """Days on which the evening tick never starts."""
    pays: dict[date, Decimal] = field(default_factory=dict[date, Decimal])
    """What a share of SGOV pays, per ex date; the cash comes a session later."""
    owed: Decimal = Decimal(0)
    since: date = FIRST_BAR
    before: Decimal = Decimal('1.002')
    """What SPY did each day until the start."""
    fee: Decimal = Decimal(0)
    """IB's commission on each order that fills."""
    formal: int = WINDOW
    """The average registered as the formal one, by the first report."""
    registered: bool = False

    def __post_init__(self) -> None:
        """Lay out prices, hours and the account's cash."""
        history = exchange_sessions(self.since, START)
        self.sessions = [*history[:-1], *exchange_sessions(START, END + timedelta(7))]
        steps = {
            'up': Decimal('1.002'),
            'down': Decimal('0.985'),
            'jump': Decimal('1.03'),
        }
        price, self.spy = Decimal(400), {}
        for session in self.sessions:
            end = next((day for day in self.moves if day >= session.day), None)
            step = steps[self.moves[end]] if end else steps['up']
            if session.day < START:
                step = self.before
            price = (price * step).quantize(Decimal('0.01'))
            self.spy[session.day] = price
        self.sgov = {session.day: Decimal(100) for session in self.sessions}
        text = ';'.join(
            f'{s.day:%Y%m%d}:0930-{s.day:%Y%m%d}:'
            f'{"1300" if s.closes.hour < 20 else "1600"}'
            for s in self.sessions
        )
        state = self.rotation.scene.ib
        state.hours = dict.fromkeys(state.hours, HoursText('US/Eastern', text, text))
        state.summary = dataclasses.replace(
            state.summary, total_cash=CASH, net_liquidation=CASH
        )
        self.rotation.scene.change_ib(state)

    @property
    def days(self) -> list[Session]:
        """Return the sessions of the seven weeks."""
        return [s for s in self.sessions if START <= s.day <= END]

    def quote(self, last: date) -> None:
        """Give both sources the bars up to a session; a day opens at the last close."""
        state, answer = self.rotation.scene.ib, dict[str, object]()
        for symbol, key, closes in (('SPY', SPY, self.spy), ('SGOV', SGOV, self.sgov)):
            bars: list[Bar] = []
            for day, close in closes.items():
                opened = bars[-1].close if bars else close
                if day <= last:
                    high, low = max(opened, close), min(opened, close)
                    bars.append(Bar(day, opened, high, low, close))
            state.bars[key, Series.TRADES] = bars
            state.bars[key, Series.ADJUSTED_LAST] = bars
            answer[symbol] = {
                'closes': {str(bar.day): str(bar.close) for bar in bars},
                'dividend_days': [],
                'split_factors': {},
            }
        state.summary = dataclasses.replace(
            state.summary, net_liquidation=state.summary.total_cash + self.stock(last)
        )
        self.rotation.scene.change_ib(state)
        (self.rotation.scene.sim / YAHOO).write_text(json.dumps(answer))

    def stock(self, day: date) -> Decimal:
        """Return what the shares at IB are worth at a close."""
        held = self.rotation.scene.ib.positions
        return held.get(SPY, 0) * self.spy[day] + held.get(SGOV, 0) * self.sgov[day]

    def tick(self, at: datetime) -> Ran:
        """Run one tick; nothing in it may reach for the network.

        Asking git whether the scene's folder could be committed takes longer
        than all the rest, and other tests cover it.
        """
        self.rotation.scene.set_clock(at)
        private = 'unignored_inside_a_working_copy'
        with (
            patch.object(config, private, return_value=False),
            patch.object(paper, private, return_value=False),
            patch.object(paper, 'activity_source', side_effect=FlexError('offline')),
        ):
            return run_with(self.rotation.scene, {})

    def live(
        self,
        *,
        until: date = END,
        fills: Callable[[date], dict[str, int]] = lambda _day: {},
    ) -> None:
        """Run the sessions from where it stopped: auction, morning tick, evening tick."""
        done = len(self.statements)
        before = self.days[done - 1].day if done else None
        for session in self.days[done:]:
            day = session.day
            if day > until:
                return
            if before is not None:
                self._distribute(day, before)
                self.quote(before)
                prices = {SPY: self.spy[before], SGOV: self.sgov[before]}
                run_auction(
                    self.rotation.scene.sim,
                    at=session.opens,
                    price=prices,
                    fills=fills(day),
                )
                self._charge(day)
                settled = self.tick(session.opens + timedelta(minutes=11))
                assert settled.status == 0, settled.output
            self.quote(day)
            if day not in self.asleep:
                self.tick(session.closes + timedelta(minutes=12))
            self._statement(day)
            before = day

    def _filled(self, day: date) -> list[BrokerExecution]:
        """Return the executions IB has for a day."""
        done = self.rotation.scene.ib.executions
        return [item for item in done if item.at.date() == day]

    def _charge(self, day: date) -> None:
        """Take the commissions of the day's fills from the cash."""
        state = self.rotation.scene.ib
        charged = self.fee * len(self._filled(day))
        state.summary = dataclasses.replace(
            state.summary, total_cash=state.summary.total_cash - charged
        )
        self.rotation.scene.change_ib(state)

    def _distribute(self, day: date, before: date) -> None:
        """Book what was owed as cash, and owe what goes ex on this day."""
        state = self.rotation.scene.ib
        self.events = {}
        if self.owed:
            self.events['Re'] = self.owed
            state.summary = dataclasses.replace(
                state.summary, total_cash=state.summary.total_cash + self.owed
            )
            self.rotation.scene.change_ib(state)
            self.owed = Decimal(0)
        shares = state.positions.get(SGOV, 0)
        if day in self.pays and shares:
            assert before < day
            self.owed = self.events['Po'] = shares * self.pays[day]

    def _income(self, day: date) -> dict[str, object]:
        """Return the statement's fields and rows on distributions."""
        paid = self.events.get('Re', Decimal(0))
        accruals = ''.join(
            f'<ChangeInDividendAccrual conid="{SGOV}" currency="USD" quantity="1" '
            f'code="{code}" exDate="{day:%Y%m%d}" payDate="{day:%Y%m%d}" '
            f'grossAmount="{amount if code == "Po" else -amount}" tax="0"/>'
            for code, amount in self.events.items()
        )
        booked = (
            f'<CashTransaction type="Dividends" conid="{SGOV}" amount="{paid}" '
            f'currency="USD" dateTime="{day:%Y%m%d}"/>'
            if paid
            else ''
        )
        return {
            'dividends': paid,
            'accrued': self.owed,
            'change': self.events.get('Po', Decimal(0)) - paid,
            'accruals': accruals,
            'booked': booked,
        }

    def _statement(self, day: date) -> None:
        """Write IB's statement of a session from the simulated account."""
        state = self.rotation.scene.ib
        trades = ''.join(
            f'<Trade conid="{done.contract_id}" currency="USD" '
            f'levelOfDetail="EXECUTION" ibExecID="{done.execution_id}" '
            f'orderReference="{done.order_ref}" ibCommissionCurrency="USD" '
            f'ibCommission="{-self.fee}"/>'
            for done in self._filled(day)
        )
        cash, stock = state.summary.total_cash, self.stock(day)
        nav = cash + stock + self.owed
        self.statements.append(
            STATEMENT.format(
                account=ACCOUNT,
                day=f'{day:%Y%m%d}',
                after=f'{day + timedelta(days=1):%Y%m%d}',
                opening=self.closing,
                nav=nav,
                cash=cash,
                stock=stock,
                trades=trades,
                fees=-self.fee * len(self._filled(day)),
                **self._income(day),
            )
        )
        self.closing = nav

    def command(self, *arguments: str, at: datetime, file: Path | None = None) -> str:
        """Run an offline paper command as of a moment."""
        out = io.StringIO()
        ports = Mock(side_effect=AssertionError('an offline command built ports'))
        with patch.object(paper, 'datetime') as clock:
            clock.now.return_value = at.astimezone(paper.REPORT_ZONE)
            status = main(
                [*arguments, '--config', str(file or self.rotation.scene.config)],
                ports,
                ports,
                stdin=io.StringIO(),
                stdout=out,
            )
        assert status == 0, out.getvalue()
        return out.getvalue()

    def register(self, at: datetime) -> None:
        """Register the configuration with the formal average, whatever runs now."""
        config = self.rotation.scene.config
        path = config.with_name('formal.toml')
        text, count = re.subn(
            r'(?m)^window = \d+$', f'window = {self.formal}', config.read_text()
        )
        assert count == 1
        path.write_text(text)
        with patch.object(paper, 'FORMAL_WINDOW', self.formal):
            self.command(
                'paper-formal', '--reason', 'the rule\nthat goes live', at=at, file=path
            )
        self.registered = True

    def readiness(self, last: date = END) -> list[str]:
        """Import the statements up to a session and return the report's lines."""
        days = [session.day for session in self.days]
        upto = days.index(last) + 1
        at = self.days[upto - 1].closes + timedelta(minutes=30)
        if not self.registered:
            self.register(at)
        path = self.rotation.scene.folder / 'activity.xml'
        path.write_text(
            '<FlexQueryResponse type="AF"><FlexStatements>'
            + ''.join(self.statements[:upto])
            + '</FlexStatements></FlexQueryResponse>'
        )
        self.command(
            'paper-backfill', '--since', str(START), '--flex', str(path), at=at
        )
        with closing(self.rotation.scene.ledger()) as ledger:
            # The comparison of fills with Flex has tests of its own.
            for batch in ledger.batches_owing_flex(ACCOUNT):
                ledger.mark_flex_compared(batch.batch_id, 'verified', at=at)
        return self.command('paper-readiness', at=at).splitlines()

    def sent(self) -> list[tuple[str, int]]:
        """Return the side and the instrument of every order that reached IB."""
        return [
            (order['side'], order['contract'])
            for order in sent_orders(self.rotation.scene.sim)
        ]


STATEMENT = (
    '<FlexStatement accountId="{account}" fromDate="{day}" toDate="{day}" '
    'period="LastBusinessDay" whenGenerated="{after};120000">'
    '<AccountInformation accountId="{account}" currency="USD"/>'
    '<ChangeInNAV startingValue="{opening}" endingValue="{nav}" commissions="{fees}" '
    'dividends="{dividends}" withholdingTax="0" depositsWithdrawals="0" '
    'interest="0" changeInDividendAccruals="{change}" changeInInterestAccruals="0"/>'
    '<EquitySummaryInBase><EquitySummaryByReportDateInBase reportDate="{day}" '
    'total="{nav}" cash="{cash}" stock="{stock}" interestAccruals="0" '
    'dividendAccruals="{accrued}"/></EquitySummaryInBase>'
    '<Trades>{trades}</Trades><CashTransactions>{booked}</CashTransactions>'
    '<ChangeInDividendAccruals>{accruals}</ChangeInDividendAccruals>'
    '</FlexStatement>'
)


def verdict(lines: list[str], number: int) -> str:
    """Return one check's verdict."""
    line = next(line for line in lines if line.startswith(f'{number}. '))
    found = re.search(r'PASS|FAIL|尚无数据', line)
    assert found, line
    return found[0]


def rotations(lines: list[str]) -> int:
    """Return how many rotations of the rule the second check counts."""
    line = next(line for line in lines if line.startswith('2. '))
    found = re.search(r'rule rotation (\d+)', line)
    assert found, line
    return int(found[1])


FLIPS = weeks('up', 'up', 'down', 'down', 'up', 'up', 'up', 'up')
"""Out at the check of 2026-11-13, back in at that of 2026-11-27."""


def test_out_and_back_in_are_two_rotations_and_nothing_is_missing(tmp_path: Path):
    """Each takes a batch that sells and one that buys; the money checks pass."""
    months = Months(Rotation(tmp_path), FLIPS)

    months.live()

    assert months.sent() == [
        ('buy', SPY),
        ('buy', SGOV),
        ('sell', SPY),
        ('buy', SGOV),
        ('sell', SGOV),
        ('buy', SPY),
    ]
    lines = months.readiness()
    assert rotations(lines) == 2, lines
    assert [verdict(lines, number) for number in (1, 3, 4, 5)] == ['PASS'] * 4, lines
    assert not any('missing order' in line for line in lines)


def test_a_buy_that_needs_a_second_try_is_still_one_rotation(tmp_path: Path):
    """The second try follows the batch that failed, under the same weekly signal."""
    months = Months(Rotation(tmp_path), FLIPS)
    failed = 'qt-paper-20261116-1-1'

    months.live(fills=lambda _day: {failed: 0})

    assert months.sent().count(('buy', SGOV)) == 3
    lines = months.readiness()
    assert rotations(lines) == 2, lines
    # The failed order itself keeps the four weeks from passing.
    assert not any('missing order' in line for line in lines)


def test_a_buy_that_never_comes_fails_the_checks_after_the_last_try(tmp_path: Path):
    """SPY is sold on Monday; the machine sleeps every evening until Friday.

    The rule would have tried on Tuesday, Wednesday and Thursday. SGOV rises
    on the Friday, so the target that was not reached costs something.
    """
    months = Months(Rotation(tmp_path), FLIPS)
    sold = date(2026, 11, 16)
    last_try, judged = date(2026, 11, 19), date(2026, 12, 4)
    months.asleep = {sold + timedelta(days=n) for n in range(4)}
    for day in months.sgov:
        if day > last_try:
            months.sgov[day] = Decimal('100.60')

    months.live(until=date(2026, 11, 18))
    before = months.readiness(date(2026, 11, 18))
    months.live(until=judged)

    assert not any('missing order' in line for line in before)
    lines = months.readiness(judged)
    missing = [line for line in lines if 'missing order' in line]
    assert missing == [
        (
            f'{last_try} ET: missing order for approved target in '
            f'qt-paper-20261113-1, contract {SGOV}'
        )
    ]
    assert 'missing targets 1' in next(line for line in lines if line[0] == '3')
    assert [verdict(lines, number) for number in (3, 4)] == ['FAIL', 'FAIL'], lines


def test_a_drift_brought_back_is_not_a_rotation(tmp_path: Path):
    """SPY jumps; it is sold on one day and SGOV bought on the next, on one signal."""
    months = Months(
        Rotation(tmp_path), weeks('up', 'up', 'jump', 'up', 'up', 'up', 'up', 'up')
    )
    # SGOV had lost some of its weight, so that there is something to buy.
    for day in months.sgov:
        if day >= date(2026, 11, 9):
            months.sgov[day] = Decimal('92')

    months.live()

    sides = months.sent()
    sell = sides.index(('sell', SPY))
    assert ('buy', SGOV) in sides[sell:], sides
    lines = months.readiness()
    assert rotations(lines) == 0, lines
    assert not any('missing order' in line for line in lines)


def test_a_follow_up_that_finds_no_room_is_no_missing_order(tmp_path: Path):
    """SPY is sold back to 90% and jumps on; SGOV's share is taken up by it."""
    months = Months(
        Rotation(tmp_path), weeks('up', 'up', 'jump', 'jump', 'up', 'up', 'up', 'up')
    )

    for day in months.sgov:
        if day >= date(2026, 11, 9):
            months.sgov[day] = Decimal(92)

    months.live()

    with closing(months.rotation.scene.ledger()) as ledger:
        states = {
            str(batch.state)
            for session in months.days
            for batch in ledger.batches_on(ACCOUNT, session.day)
            if batch.evaluation_day.weekday() < 3
        }
    assert 'no_orders' in states
    lines = months.readiness()
    assert not any('missing order' in line for line in lines), lines


@pytest.mark.parametrize('version', [1, 6])
def test_a_rotation_goes_on_over_the_upgrade_of_the_ledger(
    tmp_path: Path, version: int
):
    """The first tick with an Activity query upgrades an old ledger, in mid-rotation."""
    rotation = Rotation(tmp_path)
    path = rotation.scene.folder / 'state' / 'ledger.sqlite'
    if version == 1:
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as database:
            database.executescript(ORIGINAL_SCHEMA)
            database.execute('PRAGMA user_version = 1')
    months = Months(rotation, FLIPS)
    sale = date(2026, 11, 16)

    def configured(day: date) -> dict[str, int]:
        if day == sale:
            with closing(Ledger.open_read_only(path)) as ledger:
                assert ledger.version() == version
            rotation.configure(
                'period_days = 30', 'period_days = 30\nactivity_query_id = "7"'
            )
        return {}

    months.live(fills=configured)

    with closing(Ledger.open_read_only(path)) as ledger:
        assert ledger.version() == 6
    assert len(list(path.parent.glob('*.bak'))) == (version == 1)
    assert months.sent()[2:] == [
        ('sell', SPY),
        ('buy', SGOV),
        ('sell', SGOV),
        ('buy', SPY),
    ]
    for name in ('qt-paper-20261113-1', 'qt-paper-20261116-1'):
        assert '## Needs the owner' not in rotation.scene.report(name)
    if version == 6:
        assert rotations(months.readiness()) == 2


def test_the_checks_read_the_instruments_from_the_strategy(tmp_path: Path):
    """Neither is found by its symbol: the rule names them by contract."""
    rotation = Rotation(tmp_path)
    text = rotation.scene.config.read_text(encoding='utf-8')
    rotation.scene.config.write_text(
        text.replace('yahoo_symbol = "SPY"', 'yahoo_symbol = "OTHER"').replace(
            'yahoo_symbol = "SGOV"', 'yahoo_symbol = "BIL"'
        )
    )
    months = Months(rotation, FLIPS)
    plain = months.quote

    def quoted(last: date) -> None:
        plain(last)
        path = rotation.scene.sim / YAHOO
        answer = json.loads(path.read_text())
        path.write_text(json.dumps({'OTHER': answer['SPY'], 'BIL': answer['SGOV']}))

    months.quote = quoted
    months.live()

    assert rotations(months.readiness()) == 2


def test_the_strategys_net_value_is_its_three_parts(tmp_path: Path):
    """While it holds: 90% SPY, 9% SGOV and 1% in cash, of the cap and not the account."""
    months = Months(Rotation(tmp_path), FLIPS)
    months.live()
    months.readiness()
    monday = date(2026, 11, 2)

    lines = months.command(
        'paper-replay', at=months.days[-1].closes + timedelta(minutes=30)
    ).splitlines()

    row = next(line for line in lines if line.startswith(str(monday)))
    nav, account, stock, cash = (
        Decimal(row.split()[column]) for column in (1, 5, 6, 7)
    )
    assert account > CASH - 100
    assert nav == stock + cash
    assert abs(nav - CAP) < 100
    assert Decimal('0.97') < stock / nav < Decimal('0.99')
    assert Decimal('0.01') < cash / nav < Decimal('0.03')
    bought = [
        order.order.side is Side.BUY
        for order in months.rotation.scene.ledger().orders('qt-paper-20261030-1')
    ]
    assert bought == [True, True]


# First a drill with a very short average, then the rule itself (design 7.1).

DRILL = f'window = {WINDOW}', 'window = 2'
FORMAL = 'window = 2', 'window = 210'
SWITCH = date(2026, 11, 18)
SWINGS = weeks('up', 'down', 'up', 'up', 'up', 'up', 'up', 'up')
"""A 2-day average goes out on 2026-11-06 and back in on 2026-11-13."""


def drilled(folder: Path) -> Months:
    """Start with the drill's window; SGOV pays in November and in December.

    SPY has fallen for a year and stays below its 210-day average, whatever
    a week of the drill does.
    """
    rotation = Rotation(folder)
    rotation.configure(*DRILL)
    months = Months(
        rotation,
        SWINGS,
        since=date(2025, 10, 1),
        before=Decimal('0.999'),
        formal=paper.FORMAL_WINDOW,
    )
    months.pays = {
        date(2026, 11, 12): Decimal('0.3'),
        date(2026, 12, 1): Decimal('0.3'),
    }
    return months


def switching(months: Months) -> Callable[[date], dict[str, int]]:
    """Return what switches to the long average before the market opens on a day."""

    def switch(day: date) -> dict[str, int]:
        if day == SWITCH:
            months.rotation.configure(*FORMAL)
            months.rotation.configure('version = 1', 'version = 2')
        return {}

    return switch


def test_a_drill_makes_the_rule_rotate_both_ways(tmp_path: Path):
    """With a 2-day average a week that ends up holds SPY and one that ends down does not.

    The path is the rule's own: weekly checks, two batches, no manual target.
    SPY is bought on Tuesday the 17th. The report counts it a session later,
    because no prices are downloaded on an evening without a batch.
    """
    months = drilled(tmp_path)

    months.live(until=date(2026, 11, 18))

    line = next(x for x in months.readiness(date(2026, 11, 18)) if x[0] == '2')
    assert 'rule rotation 2 (out of SPY 1, into SPY 1), manual rotation 0' in line
    assert 'buy 3 (rule 3, manual 0) | sell 2 (rule 2, manual 0)' in line
    assert 'still needed: Treasury ex 1/2' in line


def test_the_rule_itself_takes_over_and_the_paths_are_kept(tmp_path: Path):
    """Four weeks count afresh; the drill's rotations stay, and one more adjusts.

    The long average says out while the drill had bought SPY, so the first
    weekly check after the switch sells it. That is a rotation of the rule.
    The drill's last job ran on Tuesday 2026-11-17, after the close. The four
    weeks are full on the first Tuesday evening with no drill job in them.
    """
    months = drilled(tmp_path)

    months.live(until=date(2026, 11, 25), fills=switching(months))
    adjusted = months.readiness(date(2026, 11, 25))
    months.live(until=date(2026, 12, 14))
    early = months.readiness(date(2026, 12, 14))
    months.live(until=date(2026, 12, 15))
    enough = months.readiness(date(2026, 12, 15))
    months.live()
    lines = months.readiness()

    assert 'out of SPY 2, into SPY 1' in next(x for x in adjusted if x[0] == '2')
    assert verdict(early, 3) == '尚无数据', early
    assert verdict(enough, 3) == 'PASS', enough
    assert verdict(early, 2) == 'PASS', early
    assert rotations(lines) >= 3
    assert [verdict(lines, number) for number in range(1, 6)] == ['PASS'] * 5, lines
    line = next(x for x in lines if x[0] == '2')
    for part in (
        'Treasury ex: 2 handled',
        'SPY ex: 证据期内未发生',
        'early close: 1 handled',
        'delay retry: 证据期内未发生',
    ):
        assert part in line


def test_an_early_close_the_rule_slept_through_fails_the_paths(tmp_path: Path):
    """The Friday after Thanksgiving is an evaluation day, and nobody evaluated."""
    months = drilled(tmp_path)
    friday = date(2026, 11, 27)
    months.asleep = {friday}

    months.live(fills=switching(months))

    lines = months.readiness()
    assert verdict(lines, 2) == 'FAIL', lines
    assert f'early close: 0 handled, 1 FAILED ({friday})' in '\n'.join(lines)


def test_spys_ex_date_is_seen_in_the_prices_while_it_is_not_held(tmp_path: Path):
    """The rule is out over it, so no statement shows it; the download does."""
    months = Months(Rotation(tmp_path), FLIPS)
    ex = date(2026, 11, 18)
    plain = months.quote

    def quoted(last: date) -> None:
        plain(last)
        if last < ex:
            return
        state = months.rotation.scene.ib
        state.bars[SPY, Series.ADJUSTED_LAST] = [
            bar
            if bar.day >= ex
            else Bar(
                bar.day,
                *(
                    (price * Decimal('0.997')).quantize(Decimal('0.000001'))
                    for price in (bar.open, bar.high, bar.low, bar.close)
                ),
            )
            for bar in state.bars[SPY, Series.TRADES]
        ]
        months.rotation.scene.change_ib(state)
        path = months.rotation.scene.sim / YAHOO
        answer = json.loads(path.read_text())
        answer['SPY']['dividend_days'] = [str(ex)]
        path.write_text(json.dumps(answer))

    months.quote = quoted
    months.live(until=date(2026, 12, 4))

    assert 'SPY ex: 1 handled' in '\n'.join(months.readiness(date(2026, 12, 4)))


def test_the_drill_alone_never_passes_the_four_weeks(tmp_path: Path):
    """Seven clean weeks with a 2-day average say nothing of the 210-day rule."""
    months = drilled(tmp_path)

    months.live()

    lines = months.readiness()
    line = next(x for x in lines if x[0] == '3')
    assert '演练阶段 (window 2)' in line
    assert '0 failed, 0 unknown' in line
    assert verdict(lines, 3) == '尚无数据', lines


@pytest.mark.parametrize('window', ['2', '209'])
def test_the_settings_of_a_drill_cannot_be_registered(tmp_path: Path, window: str):
    """What the file says of itself does not matter; the rule in it does."""
    months = drilled(tmp_path)
    months.live(until=START)
    config = months.rotation.scene.config
    config.write_text(
        config.read_text()
        .replace('window = 2', f'window = {window}')
        .replace('label = "paper"', 'label = "formal"')
    )

    shown = io.StringIO()
    status = main(
        ['paper-formal', '--reason', 'formal', '--config', str(config)],
        Mock(),
        Mock(),
        stdin=io.StringIO(),
        stdout=shown,
    )

    assert status == 2
    assert 'an average of 210 days' in shown.getvalue()
    lines = months.command('paper-readiness', at=months.days[0].closes).splitlines()
    assert lines[0].startswith('正式配置未登记')


def test_another_formal_setting_is_not_the_registered_one(tmp_path: Path):
    """After the switch the band differs too, so nothing counts until it is put right."""
    months = drilled(tmp_path)
    months.live(until=date(2026, 11, 18), fills=switching(months))
    months.register(months.days[0].closes)
    right = months.readiness(date(2026, 11, 18))
    months.rotation.configure('band = "0.05"', 'band = "0.04"')

    wrong = months.readiness(date(2026, 11, 18))

    assert right[0].startswith('正式阶段')
    assert wrong[0].startswith('演练阶段')
    assert verdict(wrong, 3) == '尚无数据'


def test_commissions_cost_the_model_what_they_cost_the_account(tmp_path: Path):
    """A dollar an order leaves no gap; the backtests' rate is shown beside it."""
    months = Months(Rotation(tmp_path), FLIPS, fee=Decimal(1))

    months.live()

    lines = months.readiness()
    orders = len(months.sent())
    (text,) = [item for item in lines if item.startswith('commissions ')]
    assert text.startswith(f'commissions {orders}.00 USD on ')
    assert 'at the 0.02% of the backtests it would be ' in text
    worst = next(item for item in lines if item[0] == '4')
    assert 'max 0.0000%' in worst, lines
    assert verdict(lines, 4) == 'PASS'


def test_the_phase_is_known_before_the_first_statement(tmp_path: Path):
    """The registration is made when the ledger is new and has no launch yet."""
    months = drilled(tmp_path)
    months.live(until=START)
    at = months.days[0].closes

    months.register(at)

    first = months.command('paper-readiness', at=at).splitlines()[0]
    assert first.startswith('演练阶段 | cutoff unavailable')
