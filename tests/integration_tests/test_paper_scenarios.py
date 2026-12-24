"""Seeded whole-ledger fault cases. Re-run any single pytest parameter to reproduce."""

import random
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch
lazy from pathlib import Path

import pytest

from quant_trading.broker.flex import FlexError, activity_days
from quant_trading.common.records import Fill, Target
from quant_trading.data.snapshots import Bar, Series, write_snapshot
from quant_trading.ledger.income import detail_gap
from quant_trading.ledger.instructions import (
    Overdue,
    Unordered,
    missing_instructions,
)
from quant_trading.ledger.performance import Execution
from quant_trading.ledger.store import (
    MARKET_ON_OPEN,
    Adjustment,
    AdjustmentSource,
    Ledger,
    NewBatch,
    NewOrder,
    OrderUpdate,
    PaperJob,
    SnapshotUse,
)
from quant_trading.orders.planning import MAX_FAILED_BUYS, Order, Side
from quant_trading.orders.states import BatchState, OrderState, Source
from quant_trading.run import paper
from quant_trading.run.config import load_config
from quant_trading.run.schedule import exchange_sessions
from tests.e2e_tests.scenario import ACCOUNT, QQQ, SPY, Scene, eastern
from tests.integration_tests import test_paper_evidence as fixtures

FIRST = date(2026, 10, 30)
LAST = date(2026, 12, 18)
MONDAY = date(2026, 12, 7)
NOW = eastern(LAST, '17:00')
SEED = 735991


@dataclass(frozen=True)
class Trade:
    """Planned shares and the auction outcome for one invented instruction."""

    day: date
    quantity: int
    target: int
    outcome: str = 'filled'

    @property
    def name(self) -> str:
        """Return a stable reference for matching the statement."""
        return f'qt-paper-{self.day:%Y%m%d}-1'


class Trial:
    """A real ledger, synthetic XML and checked daily bars, with one fault per case."""

    def __init__(self, folder: Path, seed: int, event: str) -> None:
        self.scene = Scene(folder, second_instrument=event == 'lost-buy')
        if event == 'lost-buy':
            self.scene.config.write_text(
                self.scene.config.read_text().replace(
                    'yahoo_symbol = "QQQ"', 'yahoo_symbol = "SGOV"'
                )
            )
        self.config = load_config(self.scene.config)
        self.config.paths.snapshots.mkdir(parents=True)
        self.days = [s.day for s in exchange_sessions(FIRST, LAST)]
        self.event = event
        rng = random.Random(seed)  # noqa: S311 - reproducible scenario generation
        self.price = Decimal(rng.randint(81, 115))
        self.size = rng.randint(70, 115)
        self.trim = rng.randint(5, 20)
        if event == 'free-shares':
            self.size = rng.randint(120, 135)
            self.price = Decimal(rng.randint(100, 115))
        self.arrival = rng.randint(50, 85)
        self.adjustment = 0
        self.fault_day = rng.choice(self.days[-12:-2])
        self.mark = (
            Decimal(rng.randint(1, 3)) / 100 if event == 'rounding' else Decimal(0)
        )
        self.drop = (
            Decimal(rng.randint(7, 12))
            if event in ('skipped', 'expired-fall', 'stopped')
            else Decimal(0)
        )
        self.step = f'seed={seed} event={event} price={self.price} buy={self.size} trim={self.trim} day={self.fault_day}'
        self.trades: dict[date, Trade] = {}
        with closing(Ledger.create(self.config.paths.ledger)) as ledger:
            self._batch(ledger, Trade(FIRST, self.size, self.size))
            held = self.size - self.trim
            self._batch(ledger, Trade(date(2026, 11, 13), -self.trim, held))
            if event in (
                'skipped',
                'expired',
                'expired-fall',
                'stopped',
                'denied',
                'cancelled',
            ):
                self._batch(ledger, Trade(date(2026, 11, 27), -held, 0, event))
            if event == 'lost-buy':
                self._batch(ledger, Trade(date(2026, 12, 4), -held, 0, 'rotate'))
            if event in ('free-shares', 'bad-cash'):
                self.adjustment = ledger.record_adjustment(
                    Adjustment(
                        ACCOUNT,
                        eastern(LAST, '12:00'),
                        AdjustmentSource.OWNER,
                        'transfer',
                        SPY,
                        self.arrival,
                        'invented delivery',
                    )
                )
            if event == 'bad-cash':
                ledger.record_adjustment(
                    Adjustment(
                        ACCOUNT,
                        eastern(LAST, '12:01'),
                        AdjustmentSource.OWNER,
                        'correction',
                        SPY,
                        -self.arrival,
                        'invented offset',
                    )
                )
            if event == 'pending':
                self._batch(ledger, Trade(date(2026, 12, 8), 1, held + 1, 'manual'))
            self._jobs(ledger)

    def _batch(self, ledger: Ledger, trade: Trade) -> None:
        day = self.days[self.days.index(trade.day) + 1]
        at = eastern(trade.day, '16:15')
        ref = trade.name + '-1'
        manual = trade.outcome == 'manual'
        side = Side.BUY if trade.quantity > 0 else Side.SELL
        targets = [
            Target('manual' if manual else 'spy-ma', SPY, trade.target, self.price)
        ]
        if trade.outcome == 'rotate':
            targets.append(Target('spy-ma', QQQ, self.size, self.price))
        ledger.create_batch(
            NewBatch(
                trade.name,
                ACCOUNT,
                manual,
                trade.day,
                day,
                eastern(day, '09:28'),
                Decimal(20000),
                1,
                self.config.file_hash,
                (SnapshotUse(SPY, 'trades', 'test'),),
                tuple(targets),
                (NewOrder(ref, Order(SPY, side, abs(trade.quantity)), MARKET_ON_OPEN),),
            ),
            at=at,
        )
        ledger.set_batch_state(trade.name, BatchState.APPROVED, at=at)
        if trade.outcome in ('skipped', 'stopped'):
            ledger.set_batch_state(trade.name, BatchState(trade.outcome), at=at)
            return
        ledger.plan_orders(trade.name, at=at)
        final = eastern(day, '09:42')
        if trade.outcome == 'denied':
            ledger.set_order_state(
                ref, OrderUpdate(OrderState.DENIED, 0, Source.SUBMITTING_RUN), at=at
            )
        else:
            ledger.set_order_state(
                ref, OrderUpdate(OrderState.SUBMITTED, 0, Source.SUBMITTING_RUN), at=at
            )
            self._finish(ledger, trade, day, ref)
        assert ledger.close_batch(trade.name, at=final)
        if not manual:
            ledger.mark_flex_compared(trade.name, 'verified', at=final)

    def _finish(self, ledger: Ledger, trade: Trade, day: date, ref: str) -> None:
        state = OrderState.FILLED
        filled = 0
        if trade.outcome.startswith('expired'):
            state = OrderState.EXPIRED
        elif trade.outcome == 'cancelled':
            state = OrderState.CANCELLED
        else:
            self.trades[day] = trade
            filled = abs(trade.quantity)
            ledger.record_fill(
                Fill(
                    f'{trade.name}.01',
                    ref,
                    SPY,
                    filled,
                    self.price,
                    eastern(day, '09:30'),
                    'api',
                )
            )
        ledger.set_order_state(
            ref, OrderUpdate(state, filled, Source.IB_RECORD), at=eastern(day, '09:41')
        )

    def _jobs(self, ledger: Ledger) -> None:
        for job, day, start, _ in paper._due(self.config, eastern(FIRST, '00:01'), NOW):
            failure = job == 'settle' and (
                (self.event == 'failed' and day == self.fault_day)
                or (self.event == 'late-failure' and day == LAST)
            )
            ledger.record_paper_job(
                ACCOUNT,
                PaperJob(
                    job,
                    day,
                    start,
                    start + timedelta(minutes=1),
                    succeeded=not failure,
                    delayed=False,
                    config_hash=self.config.trading_hash,
                ),
            )

    def _close(self, day: date) -> Decimal:
        if self.event == 'free-shares' and day == LAST:
            return self.price * Decimal('0.45')
        return self.price - self.drop if day >= date(2026, 11, 30) else self.price

    def bars(self) -> None:
        """Drop the tail independently of statement coverage."""
        count = {'late-failure': 1, 'three': 3, 'stale': 4}.get(self.event, 0)
        bars: list[Bar] = []
        for day in self.days[: len(self.days) - count]:
            close = self._close(day)
            opened = self.price if day == date(2026, 11, 30) else close
            bars.append(Bar(day, opened, max(opened, close), min(opened, close), close))
        write_snapshot(
            self.config.paths.snapshots,
            contract_id=SPY,
            series=Series.TRADES,
            bars=bars,
            downloaded_at=NOW,
        )

        if self.event == 'lost-buy':
            rally = [
                Bar(day, self.price, self.price, self.price, self.price)
                for day in self.days
            ]
            for index, day in enumerate(self.days):
                if day >= date(2026, 12, 14):
                    rally[index] = Bar(day, *[self.price * Decimal('1.20')] * 4)
            write_snapshot(
                self.config.paths.snapshots,
                contract_id=QQQ,
                series=Series.TRADES,
                bars=rally,
                downloaded_at=NOW,
            )

    def statements(self) -> dict[date, str]:
        """Construct cash independently from the model, using only executed quantities."""
        result: dict[date, str] = {}
        cash = previous = Decimal(50000)
        shares = 0
        for day in self.days:
            trade = self.trades.get(day)
            charge = Decimal(0)
            detail = ''
            if trade:
                shares += trade.quantity
                charge = Decimal('-0.50')
                cash += charge - trade.quantity * self.price
                detail = (
                    f'<Trades><Trade conid="{SPY}" currency="USD" levelOfDetail="EXECUTION" '
                    f'ibExecID="{trade.name}.01" orderReference="{trade.name}-1" '
                    f'ibCommissionCurrency="USD" ibCommission="{charge}"/></Trades>'
                )
            income = 200 if self.event == 'income' and day == self.fault_day else 0
            cash += income
            stock = shares * (self._close(day) + self.mark)
            if day == LAST and self.event == 'free-shares':
                stock += self.arrival * self._close(day)
            if day == LAST and self.event == 'adjustment':
                stock += self.price
                cash -= self.price
            nav = cash + stock
            text = (
                fixtures.STATEMENT.replace('20261204', day.strftime('%Y%m%d'))
                .replace('startingValue="50000"', f'startingValue="{previous}"')
                .replace('endingValue="50000"', f'endingValue="{nav}"')
                .replace('commissions="0"', f'commissions="{charge}"')
                .replace('dividends="0"', f'dividends="{income}"')
                .replace(
                    'total="50000" cash="50000" stock="0"',
                    f'total="{nav}" cash="{cash}" stock="{stock}"',
                )
                .replace('</FlexStatement>', detail + '</FlexStatement>')
            )
            if self.event != 'missing' or day != self.fault_day:
                result[day] = text
            previous = nav
        return result

    def run(self, *args: str) -> str:
        """Run the actual parser without any broker port."""
        with patch.object(fixtures, 'NOW', NOW):
            status, out = fixtures.run(self.scene, *args)
        assert status == 0, (self.step, args, out)
        return out

    def backfill(self, rows: list[str]) -> str:
        """Read one private XML export."""
        path = self.scene.folder / 'activity.xml'
        path.write_bytes(fixtures.xml(*rows))
        return self.run('paper-backfill', '--since', str(FIRST), '--flex', str(path))

    def load(self) -> None:
        """Exercise the effective date on both sides of a weekend."""
        self.bars()
        window = self.config.strategy.window
        with patch.object(paper, 'FORMAL_WINDOW', window):
            self.run('paper-formal', '--reason', 'invented')
        statements = self.statements()
        if self.event == 'cap':
            friday = date(2026, 12, 4)
            self.backfill([row for day, row in statements.items() if day < friday])
            self.scene.config.write_text(
                self.scene.config.read_text().replace('cap = "20000"', 'cap = "22000"')
            )
            self.run('paper-cap', '--effective', '2026-12-05')
            statements = {day: row for day, row in statements.items() if day >= friday}
        self.backfill(list(statements.values()))


FAULTS = {
    'missing': {1, 4, 5},
    'free-shares': {4, 5},
    'bad-cash': {4, 5},
    'lost-buy': {3, 4},
    'failed': {3},
    'late-failure': {3},
    'skipped': {4},
    'stopped': {4},
    'income': {1, 4, 5},
    'pending': {3},
    'expired-fall': {4},
    'stale': {1, 2, 3, 4, 5},
}
NORMAL = ('control', 'three', 'expired', 'cancelled', 'denied', 'rounding', 'cap')


def cases() -> list[tuple[int, str]]:
    """Stratify each round to cover every single injection, with deterministic seeds."""
    rng = random.Random(SEED)  # noqa: S311 - deterministic test order
    result: list[tuple[int, str]] = []
    for _ in range(2):
        events = [*FAULTS, *NORMAL]
        rng.shuffle(events)
        result.extend((rng.randrange(1_000_000), event) for event in events)
    return result


def _check_exceptions(trial: Trial, event: str) -> list[str]:
    if event == 'bad-cash':
        with patch.object(fixtures, 'NOW', NOW):
            status, message = fixtures.run(
                trial.scene,
                'paper-confirm',
                '--day',
                str(LAST),
                '--adjustment',
                str(trial.adjustment),
                '--cash-change',
                '-500',
                '--reason',
                'incorrect cash',
            )
        assert status == 1, trial.step
        assert 'expected' in message, trial.step
    lines = trial.run('paper-readiness').splitlines()
    if event == 'lost-buy':
        assert 'FAIL' in lines[3], trial.step
        assert 'FAIL' in lines[4], trial.step
    if event == 'free-shares':
        trial.run(
            'paper-confirm',
            '--day',
            str(LAST),
            '--adjustment',
            str(trial.adjustment),
            '--reason',
            'verified transfer',
        )
        after = trial.run('paper-readiness').splitlines()
        assert '含人工确认' in after[5], trial.step
        assert 'FAIL' in after[5], trial.step
    return lines


@pytest.mark.parametrize(('seed', 'event'), cases())
def test_seeded_paper_history(tmp_path: Path, seed: int, event: str):
    """One fault per history keeps the failure report directly reproducible."""
    trial = Trial(tmp_path, seed, event)
    trial.load()
    lines = _check_exceptions(trial, event)
    if event in FAULTS:
        for number in FAULTS[event]:
            assert ' PASS' not in lines[number], (trial.step, lines[number])
        if event == 'stale':
            assert all('尚无数据' in line for line in lines[1:6]), trial.step
        if event in ('skipped', 'stopped', 'expired-fall'):
            assert ' FAIL' in lines[4], (trial.step, lines[4])
        if event in ('failed', 'late-failure'):
            assert ' FAIL' in lines[3], (trial.step, lines[3])
        if event == 'pending':
            assert 'pending Flex 1' in lines[3], trial.step
    else:
        for number in (1, 4, 5):
            assert ' PASS' in lines[number], (trial.step, lines[number])
        if event == 'control':
            assert ' PASS' in lines[3], trial.step
        if event == 'cap':
            with closing(trial.scene.ledger()) as ledger:
                days = ledger.daily_values(ACCOUNT)
                assert days[date(2026, 12, 4)].capital == 20000
                assert days[date(2026, 12, 7)].capital == 22000
                assert days[date(2026, 12, 10)].capital == 22000


def test_confirm_adjustment_is_scoped_to_one_record_and_replay(tmp_path: Path):
    """An approved cash-for-shares change updates actual and model holdings just once."""
    trial = Trial(tmp_path, SEED, 'adjustment')
    trial.load()
    with closing(trial.scene.ledger()) as ledger:
        key = ledger.record_adjustment(
            Adjustment(
                ACCOUNT,
                eastern(LAST, '09:30'),
                AdjustmentSource.OWNER,
                'manual trade',
                SPY,
                1,
                'invented statement',
            )
        )
    assert 'requires paper-confirm' in trial.run('paper-readiness')
    args = [
        'paper-confirm',
        '--adjustment',
        str(key),
        '--reason',
        'linked share transfer',
        '--cash-change',
        str(-trial.price),
    ]
    assert fixtures.run(trial.scene, *args, '--day', str(FIRST))[0] == 1
    assert 'confirmation recorded' in trial.run(*args, '--day', str(LAST))
    assert 'already recorded' in trial.run(*args, '--day', str(LAST))
    report = trial.run('paper-readiness')
    assert 'linked share transfer' in report
    assert 'strategy deviation PASS' in report
    assert '含人工确认 1 项' in report.splitlines()[4]
    assert 'linked share transfer' in trial.run('paper-replay')
    with closing(trial.scene.ledger()) as ledger:
        assert not ledger.paper_exceptions('DU8888888')
        ledger.record_adjustment(
            Adjustment(
                ACCOUNT,
                eastern(LAST, '12:30'),
                AdjustmentSource.OWNER,
                'second trade',
                SPY,
                1,
                'other evidence',
            )
        )
    assert 'requires paper-confirm' in trial.run('paper-readiness')


def test_confirm_one_revision_keeps_the_original_and_all_other_checks(tmp_path: Path):
    """A correction needs a day, a reason and a validated replacement report."""
    trial = Trial(tmp_path, SEED, 'control')
    trial.load()
    path = tmp_path / 'revision.xml'
    with closing(trial.scene.ledger()) as ledger:
        old = ledger.daily_values(ACCOUNT)[LAST]
    text = trial.statements()[LAST]
    for field, amount in (
        ('endingValue', old.nav),
        ('total', old.nav),
        ('cash', old.cash),
    ):
        text = text.replace(
            f'{field}="{amount}"', f'{field}="{amount + Decimal("0.01")}"'
        )
    path.write_bytes(fixtures.xml(text))
    assert (
        fixtures.run(
            trial.scene, 'paper-backfill', '--since', str(FIRST), '--flex', str(path)
        )[0]
        == 1
    )
    args = [
        'paper-confirm',
        '--statement',
        str(path),
        '--reason',
        'revised settlement statement',
    ]
    assert fixtures.run(trial.scene, *args, '--day', str(FIRST))[0] == 2
    assert 'confirmation recorded' in trial.run(*args, '--day', str(LAST))
    assert 'already recorded' in trial.run(*args, '--day', str(LAST))
    report = trial.run('paper-readiness')
    assert 'revised settlement statement' in report
    assert report.count('含人工确认 1 项') == 4
    assert '含人工确认' not in report.splitlines()[3]
    with closing(sqlite3.connect(trial.config.paths.ledger)) as db:
        prior, revised = db.execute(
            'SELECT prior_statement,revised_statement FROM paper_exception'
        ).fetchone()
    assert str(old.nav) in prior
    assert str(old.nav + Decimal('0.01')) in revised


def test_interest_accrual_break_is_detected_even_when_nav_rolls(tmp_path: Path):
    """A broken interest balance must invalidate the two financial verdicts."""
    data = fixtures.observation(Decimal(49999))
    rows = data.values.copy()
    rows[4] = replace(rows[4], interest_change=Decimal(2))
    changed = replace(data, values=rows)
    cfg = load_config(Scene(tmp_path).config)
    out = paper._readiness(changed, cfg, None, NOW)
    assert 'accrual balances do not roll forward' in out
    assert 'strategy drawdown 尚无数据' in out
    assert 'strategy deviation 尚无数据' in out


def test_accrual_amount_and_zero_quantity_are_checked_per_row(tmp_path: Path):
    """A positive posting on one ex date cannot qualify a zero holding on another."""
    stub = '<ChangeInDividendAccrual conid="2" currency="USD" quantity="{}" code="Po" exDate="{}" payDate="20261224" grossAmount="{}" tax="0"/>'
    section = (
        '<ChangeInDividendAccruals>'
        + stub.format(1, '20261204', 1)
        + stub.format(0, '20261203', 0)
        + '</ChangeInDividendAccruals>'
    )
    text = fixtures.STATEMENT.replace('<ChangeInDividendAccruals/>', section)
    (row,) = activity_days(fixtures.xml(text), ACCOUNT)
    assert len(row.distributions) == 1
    row = replace(row, capital=Decimal(20000), dividend_change=Decimal(-200))
    assert 'accrual detail differs' in detail_gap([row], [])
    cfg = load_config(Scene(tmp_path).config)
    data = paper.Evidence(
        exchange_sessions(date(2026, 12, 3), fixtures.FRIDAY), [row], [], '', [], 0
    )
    found = paper._market_paths(data, cfg, 2, None)['SPY ex']
    assert (*found.handled, *found.failed, *found.open) == (fixtures.FRIDAY,)


def test_later_retry_is_not_counted_before_it_finishes(tmp_path: Path):
    """The December 28 retry cannot count at the December 24 evidence cutoff."""
    cfg = load_config(Scene(tmp_path).config)
    day, later = date(2026, 12, 24), date(2026, 12, 28)
    jobs = [
        PaperJob(
            'run',
            day,
            eastern(later, clock),
            eastern(later, clock) + timedelta(minutes=1),
            succeeded=ok,
            delayed=not ok,
            config_hash=cfg.trading_hash,
        )
        for clock, ok in [('07:30', False), ('08:30', True)]
    ]
    data = paper.Evidence(exchange_sessions(day, day), [], [], '', jobs, 0)
    assert not paper._market_paths(data, cfg, SPY, None)['delay retry'].handled
    later_data = replace(data, sessions=exchange_sessions(day, later))
    found = paper._market_paths(later_data, cfg, SPY, None)['delay retry']
    assert found.handled == (day,)


@pytest.mark.parametrize(
    'name',
    [
        'brokerFees',
        'withholding871m',
        'billPay',
        'corporateActionProceeds',
        'salesTax',
        'unmodeled',
    ],
)
def test_unsupported_nav_changes_are_rejected(name: str):
    """A new nonzero NAV component cannot silently enter strategy cash."""
    text = fixtures.STATEMENT.replace('<ChangeInNAV ', f'<ChangeInNAV {name}="1" ')
    with pytest.raises(FlexError, match='unsupported Change in NAV'):
        activity_days(fixtures.xml(text), ACCOUNT)


def test_bounds_are_checked_before_rounding_or_writing(tmp_path: Path):
    """Reject oversized numbers and detail lists before acquiring a write transaction."""
    text = fixtures.STATEMENT.replace('50000', '9' + '0' * 39)
    with pytest.raises(FlexError, match='amount'):
        activity_days(fixtures.xml(text), ACCOUNT)
    tx = '<CashTransaction conid="2" type="Dividends" amount="0" currency="USD" dateTime="20261204"/>'
    huge = fixtures.STATEMENT.replace(
        '</FlexStatement>',
        '<CashTransactions>' + tx * 2100 + '</CashTransactions></FlexStatement>',
    )
    scene = Scene(tmp_path)
    cfg = load_config(scene.config)
    cfg.paths.ledger.parent.mkdir()
    Ledger.create(cfg.paths.ledger).close()
    file = tmp_path / 'oversize.xml'
    file.write_bytes(fixtures.xml(huge))
    with patch.object(
        Ledger, 'backfill', side_effect=AssertionError('entered writer')
    ) as writer:
        status, out = fixtures.run(
            scene,
            'paper-backfill',
            '--since',
            str(fixtures.FRIDAY),
            '--flex',
            str(file),
        )
    assert status == 1
    assert 'exceeds' in out
    writer.assert_not_called()


def test_visible_statement_in_directory_is_refused_before_open(tmp_path: Path):
    """The XML itself must be private even when config and ledger are ignored."""
    import subprocess

    scene = Scene(tmp_path)
    cfg = load_config(scene.config)
    cfg.paths.ledger.parent.mkdir()
    Ledger.create(cfg.paths.ledger).close()
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)  # noqa: S603, S607 - fixed Git command
    (tmp_path / '.gitignore').write_text('state/\npaper.toml\nsim/\n')
    (tmp_path / 'visible.xml').write_bytes(b'invalid XML must not reach the parser')
    status, out = fixtures.run(
        scene,
        'paper-backfill',
        '--since',
        str(fixtures.FRIDAY),
        '--flex',
        str(tmp_path),
    )
    assert status == 2
    assert 'visible to git' in out


def test_mark_tolerance_only_controls_model_eligibility(tmp_path: Path):
    """Beyond the 0.05% band check 5 still has complete actual cash and marks."""
    trial = Trial(tmp_path, SEED, 'control')
    trial.mark = Decimal('0.25')
    trial.load()
    result = trial.run('paper-readiness')
    assert 'strategy deviation 尚无数据' in result
    assert 'position value inconsistent' in result
    assert 'strategy drawdown PASS' in result


def test_small_account_uses_available_funds_without_resetting_losses(tmp_path: Path):
    """A higher limit cannot dilute an account-funded loss."""
    scene = Scene(tmp_path)
    cfg = load_config(scene.config)
    cfg.paths.ledger.parent.mkdir()
    (first,) = activity_days(fixtures.xml(fixtures.STATEMENT), ACCOUNT)
    loss = replace(first, day=fixtures.MONDAY, cash=Decimal(38000), nav=Decimal(38000))
    flat = replace(loss, day=date(2026, 12, 8), opening=loss.nav)
    with closing(Ledger.create(cfg.paths.ledger)) as ledger:
        ledger.backfill(
            ACCOUNT, fixtures.FRIDAY, [first, loss, flat], capital=Decimal(80000)
        )
        values = list(ledger.daily_values(ACCOUNT).values())
    assert values[0].capital == 50000
    assert values[0].limit == 80000
    assert paper.drawdown(values) == Decimal('0.24')


def test_incremental_daily_history_keeps_the_first_mark_and_recovers_gaps(
    tmp_path: Path,
):
    """Save only later bars. A missing intervening session must remain recoverable."""
    from unittest.mock import Mock

    from quant_trading.data.snapshots import SnapshotError, read_snapshot, snapshots
    from quant_trading.ledger.performance import prices_for

    config = load_config(Scene(tmp_path).config)
    folder = config.paths.snapshots / 'paper-days'
    folder.mkdir(parents=True)
    ports = Mock()
    monday = fixtures.MONDAY
    tuesday = monday + timedelta(days=1)
    wednesday = tuesday + timedelta(days=1)

    def capture(today: date, days: list[date], price: int) -> None:
        ports.clock.now.return_value = eastern(today, '09:41')
        ports.broker.daily_bars.return_value = [
            Bar(day, *[Decimal(price)] * 4) for day in days
        ]
        paper._capture_bars(config, ports, folder, today)

    capture(tuesday, [fixtures.FRIDAY, monday, tuesday], 100)
    with pytest.raises(SnapshotError, match='intermediate'):
        capture(wednesday + timedelta(days=1), [monday, wednesday], 110)
    capture(wednesday + timedelta(days=1), [monday, tuesday, wednesday], 110)
    saved = snapshots(folder, SPY, Series.TRADES)
    assert [read_snapshot(item.path).height for item in saved] == [2, 2]
    prices = prices_for(config.paths.snapshots, SPY, fixtures.FRIDAY)
    assert prices[monday][1] == 100
    assert prices[tuesday][1] == 110


def test_v4_upgrade_preserves_old_limits_and_rejects_retroactive_changes(
    tmp_path: Path,
):
    """Keep historical amounts and their dates when opening the last released layout."""
    from quant_trading.ledger.store import VALIDATED_SCHEMA

    scene = Scene(tmp_path)
    cfg = load_config(scene.config)
    path = cfg.paths.ledger
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.executescript(VALIDATED_SCHEMA)
        db.execute('PRAGMA user_version=4')
        db.execute('INSERT INTO paper_launch VALUES (?,?)', (ACCOUNT, str(FIRST)))
        for day, cap in ((FIRST, '20000'), (LAST, '22000')):
            db.execute(
                'INSERT INTO paper_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (ACCOUNT, str(day), '50000', '50000', '50000', *(['0'] * 8), ''),
            )
            db.execute('INSERT INTO paper_cap VALUES (?,?,?)', (ACCOUNT, str(day), cap))
        db.commit()
    with closing(Ledger.open(path)) as ledger:
        ledger.set_paper_limit(
            ACCOUNT,
            LAST + timedelta(days=1),
            Decimal(25000),
            backup=tmp_path / 'old.bak',
        )
        assert ledger.version() == 6
        values = ledger.daily_values(ACCOUNT)
        assert values[FIRST].limit == 20000
        assert values[LAST].limit == 22000
    assert fixtures.run(scene, 'paper-cap', '--effective', str(LAST))[0] == 1
    with closing(Ledger.open_read_only(tmp_path / 'old.bak')) as ledger:
        assert ledger.version() == 4


def test_adjustment_cash_must_match_the_statement_and_can_be_corrected(tmp_path: Path):
    """A later entry may confirm a Friday event. Superseding a legacy typo retains its evidence."""
    trial = Trial(tmp_path, SEED, 'adjustment')
    trial.load()
    with closing(trial.scene.ledger()) as ledger:
        key = ledger.record_adjustment(
            Adjustment(
                ACCOUNT,
                eastern(LAST + timedelta(days=1), '12:00'),
                AdjustmentSource.OWNER,
                'transfer',
                SPY,
                1,
                'later record',
            )
        )
    args = [
        'paper-confirm',
        '--day',
        str(LAST),
        '--adjustment',
        str(key),
        '--reason',
        'delayed record',
    ]
    with patch.object(fixtures, 'NOW', eastern(LAST + timedelta(days=3), '12:00')):
        status, message = fixtures.run(trial.scene, *args, '--cash-change', '-500')
        assert status == 1
        assert f'expected -{trial.price}' in message
        assert (
            fixtures.run(trial.scene, *args, '--cash-change', str(-trial.price))[0] == 0
        )
    with closing(sqlite3.connect(trial.config.paths.ledger)) as db:
        db.execute(
            "UPDATE paper_exception SET cash='-500' WHERE adjustment_id=?", (key,)
        )
        db.commit()
    assert 'strategy deviation 尚无数据' in trial.run('paper-readiness')
    trial.run(*args, '--cash-change', str(-trial.price), '--replace', '1')
    output = trial.run('paper-readiness')
    assert 'strategy deviation PASS' in output
    assert 'superseded by #2' in output
    assert '含人工确认 1 项' in output.splitlines()[5]
    assert 'superseded by #2' in trial.run('paper-replay')


def test_new_limit_replaces_wrong_date_and_retains_history(tmp_path: Path):
    """The prior and corrected effective dates remain visible."""
    trial = Trial(tmp_path, SEED, 'control')
    trial.bars()
    rows = trial.statements()
    trial.backfill([text for day, text in rows.items() if day < date(2026, 12, 4)])
    cfg = trial.scene.config
    cfg.write_text(cfg.read_text().replace('cap = "20000"', 'cap = "22000"'))
    trial.run('paper-cap', '--effective', '2072-12-05')
    trial.run(
        'paper-cap',
        '--effective',
        '2026-12-05',
        '--replace',
        '2072-12-05',
        '--reason',
        'wrong year',
    )
    trial.backfill(list(rows.values()))
    with closing(trial.scene.ledger()) as ledger:
        assert ledger.daily_values(ACCOUNT)[LAST].capital == 22000
    for command in ('paper-readiness', 'paper-replay'):
        out = trial.run(command)
        assert '2072-12-05' in out
        assert 'superseded' in out
        assert '2026-12-05' in out
        assert 'wrong year' in out


def test_duplicate_identifiers_are_refused_atomically(tmp_path: Path):
    """A repeated option cannot silently select the last adjustment."""
    trial = Trial(tmp_path, SEED, 'control')
    trial.load()
    with closing(trial.scene.ledger()) as ledger:
        for quantity in (1, -1):
            ledger.record_adjustment(
                Adjustment(
                    ACCOUNT,
                    eastern(LAST, '12:00'),
                    AdjustmentSource.OWNER,
                    'correction',
                    SPY,
                    quantity,
                    'record',
                )
            )
    with pytest.raises(SystemExit) as stopped:
        fixtures.run(
            trial.scene,
            'paper-confirm',
            '--day',
            str(LAST),
            '--reason',
            'two items',
            '--adjustment',
            '1',
            '--adjustment',
            '2',
        )
    assert stopped.value.code == 2
    with closing(trial.scene.ledger()) as ledger:
        assert ledger.paper_exceptions(ACCOUNT) == []


def test_refund_without_references_can_be_linked_and_replaced(tmp_path: Path):
    """The operator links the credit to a specific earlier debit in the same instrument."""
    trial = Trial(tmp_path, SEED, 'control')
    trial.bars()
    rows = trial.statements()
    original = trial.days[-3]
    for day, amount in [(original, -3), (trial.days[-2], -3), (LAST, 3)]:
        rows[day] = (
            rows[day]
            .replace('withholdingTax="0"', f'withholdingTax="{amount}"')
            .replace(
                '</FlexStatement>',
                f'<CashTransactions><CashTransaction currency="USD" type="Withholding Tax" '
                f'conid="{SPY}" amount="{amount}" dateTime="{day:%Y%m%d}"/></CashTransactions></FlexStatement>',
            )
        )
    trial.backfill(list(rows.values()))
    before = trial.run('paper-readiness')
    assert 'unmatched tax credit' in before
    assert 'strategy drawdown 尚无数据' in before
    args = (
        'paper-confirm',
        '--day',
        str(LAST),
        '--refund',
        '1',
        '--reason',
        'checked withholding notice',
    )
    trial.run(*args, '--withholding', f'{original}/1')
    after = trial.run('paper-readiness')
    assert 'daily records PASS' in after
    assert '含人工确认 1 项' in after.splitlines()[5]
    assert f'original withholding {original}' in trial.run('paper-replay')
    trial.run(*args, '--withholding', f'{trial.days[-2]}/1', '--replace', '1')
    result = trial.run('paper-replay')
    assert 'superseded by #2' in result
    assert f'original withholding {trial.days[-2]}' in result


def test_optional_display_metrics_are_ignored():
    """Summary statistics and P&L attribution do not add cash."""
    text = fixtures.STATEMENT.replace(
        '<ChangeInNAV ', '<ChangeInNAV twr="1" realized="2" changeInUnrealized="-3" '
    )
    assert activity_days(fixtures.xml(text), ACCOUNT) == activity_days(
        fixtures.xml(fixtures.STATEMENT), ACCOUNT
    )


def test_asset_transfer_is_not_strategy_profit(tmp_path: Path):
    """A reported transfer still requires an adjustment and confirmation."""
    trial = Trial(tmp_path, SEED, 'free-shares')
    trial.bars()
    rows = trial.statements()
    transfer = trial.arrival * trial._close(LAST)
    rows[LAST] = rows[LAST].replace(
        '<ChangeInNAV ', f'<ChangeInNAV assetTransfers="{transfer}" '
    )
    trial.backfill(list(rows.values()))
    assert 'drawdown 尚无数据' in trial.run('paper-readiness')
    trial.run(
        'paper-confirm',
        '--day',
        str(LAST),
        '--adjustment',
        str(trial.adjustment),
        '--reason',
        'custody transfer',
    )
    assert 'drawdown FAIL' in trial.run('paper-readiness')


@pytest.mark.parametrize(
    ('bought', 'due'),
    [
        (1, None),
        (3, None),
        (4, 'late'),
        (None, 'missing'),
    ],
)
def test_a_purchase_is_due_by_the_third_session_after_the_sale(
    bought: int | None, due: str | None
):
    """Thanksgiving and a weekend are no sessions. The model buys on the first."""
    sold = date(2026, 11, 25)
    days = [s.day for s in exchange_sessions(sold, date(2026, 12, 3))]
    goal = Unordered('decision', sold, QQQ, 50, selling=True, at_open=True)
    trades = [Execution(sold, 'decision', SPY, -10, 0, at_open=True, complete=True)]
    if bought is not None:
        trades.append(
            Execution(
                days[bought],
                'later',
                QQQ,
                50,
                50,
                at_open=True,
                complete=True,
                signal_batch='decision',
            )
        )

    found = missing_instructions([goal], trades, days, ())

    assert [(item.day, item.target, item.shares) for item in found.model] == (
        [] if bought == 1 else [(date(2026, 11, 27), 50, 0)]
    )
    late = days[4] if due == 'late' else None
    assert found.overdue == (
        [Overdue(date(2026, 12, 1), 'decision', QQQ, late)] if due else []
    )
    # Before the third session has closed nothing is overdue.
    early = missing_instructions([goal], trades[:1], days[:MAX_FAILED_BUYS], ())
    assert not early.overdue


def test_only_a_purchase_of_the_same_decision_fulfils_a_target():
    """One of another signal does not, and a later decision ends the waiting."""
    sold = date(2026, 11, 25)
    days = [s.day for s in exchange_sessions(sold, date(2026, 12, 3))]
    goal = Unordered('decision', sold, QQQ, 50, selling=True, at_open=True)
    second = replace(goal, batch='decision-2', target=49, check='decision')
    sale = Execution(sold, 'decision', SPY, -10, 0, at_open=True, complete=True)
    other = replace(sale, day=days[1], contract=QQQ, shares=50, batch='x')

    found = missing_instructions([goal, second], [sale, other], days, ())

    assert found.overdue == [Overdue(date(2026, 12, 1), 'decision', QQQ)]
    fills = {'decision': sold, 'next': days[3]}
    ended = missing_instructions([goal], [sale], days, (), decisions=fills)
    assert not ended.overdue
    assert [item.day for item in ended.model] == [days[1]]


def test_an_approved_batch_brings_the_model_to_every_target():
    """The account holds none, so there was no order; the model may hold some."""
    goal = Unordered('decision', MONDAY, SPY, 0, selling=False, at_open=True)

    found = missing_instructions([goal], [], [MONDAY], ())

    assert [(item.day, item.target) for item in found.model] == [(MONDAY, 0)]
    assert not found.overdue


def test_cash_residual_excludes_fills_fees_interest_distributions_and_deposits(
    tmp_path: Path,
):
    """Use a real recorded purchase and known external movements, leaving one residual."""
    trial = Trial(tmp_path, SEED, 'control')
    trial.load()
    day = trial.days[1]
    with closing(trial.scene.ledger()) as ledger:
        values = ledger.daily_values(ACCOUNT)
        current = values[day]
        assert ledger.adjustment_cash(ACCOUNT, day, values) == 0
        values[day] = replace(
            current,
            dividends=Decimal(100),
            withholding=Decimal(-30),
            flows=Decimal(500),
            interest=Decimal(7),
            cash=current.cash + Decimal(572),
        )
        assert ledger.adjustment_cash(ACCOUNT, day, values) == -5


def test_legacy_confirmation_survives_the_version_six_upgrade(tmp_path: Path):
    """Retain the old confirmation ID, prior statement evidence and rollback copy."""
    from quant_trading.ledger.store import AUDITED_SCHEMA

    path = tmp_path / 'ledger'
    backup = tmp_path / 'v5.bak'
    with closing(sqlite3.connect(path)) as db:
        db.executescript(AUDITED_SCHEMA)
        db.execute('PRAGMA user_version=5')
        db.execute('INSERT INTO paper_launch VALUES (?,?)', (ACCOUNT, str(FIRST)))
        db.execute(
            'INSERT INTO paper_limit VALUES (?,?,?)', (ACCOUNT, str(FIRST), '20000')
        )
        db.execute(
            'INSERT INTO paper_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (ACCOUNT, str(FIRST), '50000', '50000', '50000', *(['0'] * 8), ''),
        )
        db.execute(
            'INSERT INTO paper_exception VALUES (?,?,?,?,?,?,?,?,?)',
            (
                7,
                ACCOUNT,
                str(FIRST),
                NOW.isoformat(),
                'original review',
                None,
                None,
                'old',
                'new',
            ),
        )
        db.commit()
    with closing(Ledger.open(path)) as ledger:
        assert ledger.paper_exceptions(ACCOUNT)[0].number == 7
        ledger.set_paper_limit(ACCOUNT, LAST, Decimal(22000), backup=backup)
        assert ledger.version() == 6
        assert ledger.paper_exceptions(ACCOUNT)[0].reason == 'original review'
    with closing(Ledger.open_read_only(backup)) as ledger:
        assert ledger.version() == 5
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            'SELECT id,prior_statement,revised_statement FROM paper_exception'
        ).fetchone() == (7, 'old', 'new')
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
