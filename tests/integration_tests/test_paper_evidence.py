"""Paper evidence from local Activity XML, simulated auctions and real snapshots."""

import io
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
lazy from pathlib import Path

import pytest

from quant_trading.broker import flex
from quant_trading.broker.flex import FlexError, activity_days
from quant_trading.common.records import Distribution
from quant_trading.data.snapshots import Bar, Series, write_snapshot
from quant_trading.ledger.income import detail_gap, refunds
from quant_trading.ledger.performance import Execution, drawdown, replay, strategy_days
from quant_trading.ledger.store import ORIGINAL_SCHEMA, Ledger, LedgerError, PaperJob
from quant_trading.run import paper
from quant_trading.run.cli import main
from quant_trading.run.config import load_config
from quant_trading.run.schedule import exchange_sessions
from tests.e2e_tests import command as simulated
from tests.e2e_tests.scenario import ACCOUNT, SPY, Scene, eastern, rising
from tests.e2e_tests.sim import run_auction
from tests.unit_tests.broker.test_flex import ACCEPTED, QUERY, TOKEN, Service
lazy from quant_trading.common.records import DailyValue

FRIDAY = date(2026, 12, 4)
MONDAY = date(2026, 12, 7)
NOW = eastern(MONDAY, '17:00')
STATEMENT = f"""<FlexStatement accountId="{ACCOUNT}" fromDate="20261204" toDate="20261204" whenGenerated="20270201;120000">
<AccountInformation currency="USD"/>
<EquitySummaryInBase>
<EquitySummaryByReportDateInBase reportDate="20261204" interestAccruals="0" dividendAccruals="0" total="50000" cash="50000" stock="0"/>
</EquitySummaryInBase>
<ChangeInNAV startingValue="50000" endingValue="50000" commissions="0" dividends="0"
 withholdingTax="0" depositsWithdrawals="0" interest="0"
 changeInDividendAccruals="0" changeInInterestAccruals="0"/>
<ChangeInDividendAccruals/>
</FlexStatement>"""
PURCHASE = (
    STATEMENT.replace('20261204', '20261207')
    .replace(
        'total="50000" cash="50000" stock="0"',
        'total="50045" cash="30173" stock="19872"',
    )
    .replace(
        'endingValue="50000" commissions="0"', 'endingValue="50045" commissions="-1"'
    )
)


def xml(*statements: str) -> bytes:
    """Wrap one or more invented daily statements."""
    statements = tuple(
        row.replace(
            '</FlexStatement>',
            ('' if '<Trades' in row else '<Trades/>')
            + ('' if '<CashTransactions' in row else '<CashTransactions/>')
            + '</FlexStatement>',
        )
        for row in statements
    )
    return (
        '<FlexQueryResponse type="AF"><FlexStatements>'
        + ''.join(statements)
        + '</FlexStatements></FlexQueryResponse>'
    ).encode()


def run(scene: Scene, *args: str) -> tuple[int, str]:
    """Use the actual command parser and refuse any construction of broker ports."""
    out = io.StringIO()
    ports = Mock(side_effect=AssertionError('offline command built broker ports'))
    before = os.umask(0o077)
    try:
        with patch.object(paper, 'datetime') as clock:
            clock.now.return_value = NOW
            status = main(
                [*args, '--config', str(scene.config)],
                ports,
                ports,
                stdin=io.StringIO(),
                stdout=out,
            )
    finally:
        os.umask(before)
    ports.assert_not_called()
    return status, out.getvalue()


def populated(scene: Scene) -> Path:
    """Run the scheduler through a delayed bar, retry and a filled opening order."""
    scene.set_closes(rising(date(2026, 12, 3)))
    scene.set_clock(eastern(FRIDAY, '16:12'))
    assert scene.run('scheduled').status == 1
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(FRIDAY, '16:42'))
    assert scene.run('scheduled').status == 0
    run_auction(scene.sim, at=eastern(MONDAY, '09:30'), price=Decimal(431))
    scene.set_clock(eastern(MONDAY, '09:41'))
    assert scene.run('scheduled').status == 0
    path = scene.folder / 'activity.xml'
    with closing(scene.ledger()) as ledger:
        (order,) = ledger.account_orders(ACCOUNT)
        (fill,) = ledger.fills(order.client_order_id)
    trade = (
        f'<Trades><Trade conid="{SPY}" ibExecID="{fill.execution_id}" '
        f'orderReference="{order.client_order_id}" currency="USD" '
        'levelOfDetail="EXECUTION" ibCommissionCurrency="USD" ibCommission="-1"/></Trades>'
    )
    path.write_bytes(
        xml(STATEMENT, PURCHASE.replace('</FlexStatement>', trade + '</FlexStatement>'))
    )
    return path


def test_end_to_end_with_a_missing_bar_then_a_complete_read_only_replay(tmp_path: Path):
    """The fill price is 431. Model open 430, close 432, size 46, IB's commission 1."""
    scene = Scene(tmp_path)
    report = populated(scene)
    command = ('paper-backfill', '--since', str(FRIDAY), '--flex', str(report))
    status, result = run(scene, *command)
    assert status == 0
    assert 'added 2, covered 2/2' in result
    assert 'added 0' in run(scene, *command)[1]
    with closing(scene.ledger()) as ledger:
        assert ledger.daily_values(ACCOUNT)[MONDAY].commissions == -1
        assert ledger.daily_values('DU0000002') == {}
        assert [job.succeeded for job in ledger.paper_jobs(ACCOUNT)] == [
            False,
            True,
            True,
        ]
    assert 'missing TRADES bar' in run(scene, 'paper-replay')[1]
    config = load_config(scene.config)
    write_snapshot(
        config.paths.snapshots,
        contract_id=SPY,
        series=Series.TRADES,
        bars=[Bar(MONDAY, Decimal(430), Decimal(432), Decimal(430), Decimal(432))],
        downloaded_at=NOW,
    )
    before = config.paths.ledger.read_bytes()
    status, result = run(scene, 'paper-replay')
    assert status == 0
    assert '20045.00   20091.00' in result
    assert 'cumulative gap -0.2290%' in result
    assert 'largest daily gaps: 2026-12-07 -0.2300%' in result
    assert (
        'commissions 1.00 USD on 19826.00 USD traded, 0.0050% one way; '
        'at the 0.02% of the backtests it would be 3.97 USD'
    ) in result
    status, result = run(scene, 'paper-readiness')
    assert status == 0
    assert 'daily records PASS' in result
    assert 'buy 1 (rule 1, manual 0) | sell 0 (rule 0, manual 0)' in result
    assert 'rule rotation 0 (out of SPY 0, into SPY 0)' in result
    assert 'delay retry: 1 handled' in result
    assert 'SPY ex: 尚未核对到 2026-12-07' in result
    assert 'four weeks 尚无数据' in result
    assert 'deviation 尚无数据' in result
    assert 'drawdown 尚无数据' in result
    assert config.paths.ledger.read_bytes() == before
    assert ACCOUNT not in result


def test_legacy_ledger_rolls_back_upgrade_on_conflict_and_preserves_history(
    tmp_path: Path,
):
    """The legacy schema stays readable before, during a failed import and after upgrade."""
    path = tmp_path / 'ledger'
    with closing(sqlite3.connect(path)) as db:
        db.executescript(ORIGINAL_SCHEMA)
        db.execute('PRAGMA user_version = 1')
    first, second = activity_days(xml(STATEMENT, PURCHASE), ACCOUNT)
    with closing(Ledger.open(path)) as ledger:
        ledger.open_difference(ACCOUNT, 'earlier difference', at=NOW)
        with pytest.raises(LedgerError, match='backup is required'):
            ledger.backfill(ACCOUNT, FRIDAY, [first], capital=Decimal(20000))
        with pytest.raises(FileExistsError):
            ledger.backfill(
                ACCOUNT, FRIDAY, [first], capital=Decimal(20000), backup=path
            )
        with pytest.raises(LedgerError, match='conflicting'):
            ledger.backfill(
                ACCOUNT,
                FRIDAY,
                [first, replace(first, cash=Decimal(1))],
                capital=Decimal(20000),
                backup=tmp_path / 'failed.bak',
            )
    assert not (tmp_path / 'failed.bak').exists()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (1,)
    with closing(Ledger.open_read_only(path)) as ledger:
        assert ledger.daily_values(ACCOUNT) == {}
    with closing(Ledger.open(path)) as ledger:
        assert (
            ledger.backfill(
                ACCOUNT,
                FRIDAY,
                [second],
                capital=Decimal(20000),
                backup=tmp_path / 'original.bak',
            )
            == 1
        )
        with pytest.raises(LedgerError, match='conflicting'):
            ledger.backfill(
                ACCOUNT,
                FRIDAY,
                [first, replace(second, nav=Decimal(9))],
                capital=Decimal(20000),
            )
        assert ledger.daily_values(ACCOUNT) == {
            MONDAY: replace(second, capital=Decimal(20000), limit=Decimal(20000))
        }
        assert (
            ledger.backfill(ACCOUNT, FRIDAY, [first, second], capital=Decimal(20000))
            == 1
        )
        assert ledger.open_differences(ACCOUNT)[0].description == 'earlier difference'
    with closing(Ledger.open_read_only(tmp_path / 'original.bak')) as restored:
        assert restored.version() == 1
        assert restored.open_differences(ACCOUNT)[0].description == 'earlier difference'


def test_download_restarts_after_the_last_verified_session_and_backs_up_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A wrong date stops this import. Retry requests just the missing Monday."""
    scene = Scene(tmp_path)
    scene.config.write_text(
        scene.config.read_text() + f'activity_query_id = "{QUERY}"\n'
    )
    config = load_config(scene.config)
    assert QUERY not in repr(config)
    path = config.paths.ledger
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.executescript(ORIGINAL_SCHEMA)
        db.execute('PRAGMA user_version = 1')
    original = path.read_bytes()
    purchase = PURCHASE.replace(
        '</FlexStatement>',
        f'<Trades><Trade conid="{SPY}" ibExecID="buy.01" orderReference="buy" '
        'currency="USD" levelOfDetail="EXECUTION" ibCommissionCurrency="USD" ibCommission="-1"/></Trades></FlexStatement>',
    )
    service = Service(
        ACCEPTED, xml(STATEMENT), ACCEPTED, xml(STATEMENT), ACCEPTED, xml(purchase)
    )
    monkeypatch.setenv('QT_FLEX_TOKEN', TOKEN)
    monkeypatch.setenv('QT_FLEX_QUERY_ID', '999')
    monkeypatch.setattr(
        flex,
        'FlexWebService',
        partial(flex.FlexWebService, fetch=service.fetch, sleep=service.waited.append),
    )
    command = ('paper-backfill', '--since', str(FRIDAY))
    status, result = run(scene, *command)
    assert status == 1
    assert '2026-12-07' in result
    assert TOKEN not in result
    assert QUERY not in result
    assert 'added 1, covered 2/2' in run(scene, *command)[1]
    assert 'added 0, covered 2/2' in run(scene, *command)[1]
    requests = [parse_qs(urlsplit(url).query) for url in service.asked[::2]]
    assert [r['fd'] for r in requests] == [['20261204'], ['20261207'], ['20261207']]
    assert all(
        r['fd'] == r['td'] and r['q'] == [QUERY] and r['t'] == [TOKEN] for r in requests
    )
    (backup,) = path.parent.glob('ledger.sqlite.v1-*.bak')
    assert backup.stat().st_mode & 0o077 == 0
    assert backup.read_bytes() == original
    with closing(Ledger.open_read_only(backup)) as restored:
        assert restored.version() == 1
    with closing(scene.ledger()) as ledger:
        assert list(ledger.daily_values(ACCOUNT)) == [FRIDAY, MONDAY]


@pytest.mark.parametrize('case', ['available', 'unavailable'])
def test_daily_settlement_precedes_activity_and_keeps_its_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
):
    """A failed Activity fetch leaves the batch closed and the tick complete."""
    scene = Scene(tmp_path)
    scene.config.write_text(
        scene.config.read_text() + f'activity_query_id = "{QUERY}"\n'
    )
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(FRIDAY, '16:12'))
    run_tick = [str(scene.sim), 'scheduled', '--config', str(scene.config)]
    available = case == 'available'
    source = Mock()
    called: list[date] = []

    def activity(account: str, day: date) -> DailyValue:
        with closing(scene.ledger()) as ledger:
            assert ledger.batch('qt-paper-20261204-1').state == 'closed'
        called.append(day)
        if not available:
            raise OSError('private detail')
        return activity_days(xml(STATEMENT), account)[0]

    source.activity.side_effect = activity
    monkeypatch.setattr(paper, 'activity_source', Mock(return_value=source))
    assert simulated.run(run_tick) == 0
    assert not called
    run_auction(scene.sim, at=eastern(MONDAY, '09:30'), price=Decimal(431))
    scene.set_clock(eastern(MONDAY, '09:41'))
    assert simulated.run(run_tick) == 0
    assert simulated.run(run_tick) == 0
    assert called == [FRIDAY]
    output = capsys.readouterr().out
    assert ('warning: Activity Flex import failed' in output) != available
    assert 'private detail' not in output
    with closing(scene.ledger()) as ledger:
        assert ledger.paper_jobs(ACCOUNT)[-1].succeeded
        assert (FRIDAY in ledger.daily_values(ACCOUNT)) == available


def test_configured_reserve_then_sgov_then_cli(tmp_path: Path):
    """A CLI symbol cannot override a configured instrument."""
    config = load_config(Scene(tmp_path, second_instrument=True).config)
    other = config.instruments[1]
    assert paper._treasury(config, other.yahoo_symbol) == other.contract_id
    sgov = replace(other, yahoo_symbol='SGOV', contract_id=3)
    config = replace(config, instruments=(*config.instruments, sgov))
    assert paper._treasury(config, other.yahoo_symbol) == 3
    strategy = Mock(reserve=Mock(contract_id=other.contract_id))
    assert (
        paper._treasury(replace(config, strategy=strategy), 'SGOV') == other.contract_id
    )


def test_a_late_report_does_not_starve_older_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Monday is not ready on Tuesday. The prior Friday still gets imported."""
    scene = Scene(tmp_path)
    config = replace(load_config(scene.config), activity_query_id=QUERY)
    config.paths.ledger.parent.mkdir()
    Ledger.create(config.paths.ledger).close()
    thursday = date(2026, 12, 3)
    first, friday = activity_days(
        xml(STATEMENT.replace('20261204', '20261203'), STATEMENT), ACCOUNT
    )
    with closing(scene.ledger()) as ledger:
        ledger.backfill(ACCOUNT, thursday, [first], capital=Decimal(20000))
    source = Mock()
    source.activity.side_effect = [FlexError('not ready'), friday]
    monkeypatch.setattr(paper, 'activity_source', Mock(return_value=source))
    output = paper.after_settlement(config, eastern(date(2026, 12, 8), '09:41'))
    assert 'warning: Activity Flex import failed on 2026-12-07' in output
    assert [call.args[1] for call in source.activity.call_args_list] == [MONDAY, FRIDAY]
    with closing(scene.ledger()) as ledger:
        assert list(ledger.daily_values(ACCOUNT)) == [thursday, FRIDAY]


def test_backup_write_failure_prevents_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An unsynced backup is not evidence for an upgrade."""
    scene = Scene(tmp_path)
    config = load_config(scene.config)
    path = config.paths.ledger
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.executescript(ORIGINAL_SCHEMA)
        db.execute('PRAGMA user_version = 1')
    statement = tmp_path / 'daily.xml'
    statement.write_bytes(xml(STATEMENT))
    command = ('paper-backfill', '--since', str(FRIDAY), '--flex', str(statement))
    with monkeypatch.context() as patcher:
        patcher.setattr(os, 'fsync', Mock(side_effect=OSError('private detail')))
        status, message = run(scene, *command)
    assert status == 1
    assert 'private detail' not in message
    assert not list(path.parent.glob('*.bak'))
    with closing(scene.ledger()) as ledger:
        assert ledger.version() == 1
    status, message = run(scene, *command)
    assert status == 0
    assert 'version 1 backup suffix' in message


@pytest.mark.parametrize(
    ('original', 'bad'),
    [
        ('USD', 'EUR'),
        (ACCOUNT, 'DU99999'),
        ('toDate="20261204"', 'toDate="20261207"'),
        ('commissions="0"', ''),
        ('withholdingTax="0"', 'withholdingTax="NaN"'),
        ('endingValue="50000"', 'endingValue="1"'),
    ],
)
def test_incomplete_or_wrong_activity_is_never_a_zero_day(original: str, bad: str):
    """Refuse a different account, currency, reporting period or incomplete amount."""
    with pytest.raises(FlexError):
        activity_days(xml(STATEMENT.replace(original, bad)), ACCOUNT)


def test_missing_history_does_not_create_or_pass_a_ledger(tmp_path: Path):
    """Neither command can create ledger state or use a live configuration."""
    scene = Scene(tmp_path)
    status, result = run(scene, 'paper-readiness')
    assert status == 0
    assert result.count('尚无数据') == 5
    assert run(scene, 'paper-replay')[0] == 1
    scene.config.write_text(
        scene.config.read_text().replace('mode = "paper"', 'mode = "live"')
    )
    assert run(scene, 'paper-readiness')[0] == 2
    assert not (tmp_path / 'state').exists()


def test_nav_flows_accruals_and_refunds(tmp_path: Path):
    """Paying an accrued dividend leaves only its tax refund as new income."""
    statement = (
        STATEMENT.replace('withholdingTax="0"', 'withholdingTax="2"')
        .replace('dividends="0"', 'dividends="10"')
        .replace('changeInDividendAccruals="0"', 'changeInDividendAccruals="-10"')
        .replace(
            '<ChangeInDividendAccruals/>',
            f'<ChangeInDividendAccruals><ChangeInDividendAccrual conid="{SPY}" exDate="20261204" quantity="10" code="Po" payDate="20261207" grossAmount="10" tax="0" currency="USD"/></ChangeInDividendAccruals>',
        )
    )
    (row,) = activity_days(xml(statement), ACCOUNT)
    row = replace(row, capital=Decimal(50000))
    assert row.ex_contracts == {SPY}
    assert replay([row], [], tmp_path)[0].model == 50002
    first = replace(
        row,
        nav=Decimal(90000),
        cash=Decimal(90000),
        flows=Decimal(50000),
        dividend_change=Decimal(0),
    )
    second = replace(
        row,
        day=MONDAY,
        opening=first.nav,
        nav=Decimal(40000),
        cash=Decimal(40000),
        dividend_change=Decimal(0),
        flows=Decimal(-50000),
    )
    assert drawdown([first, second]) == Decimal('0.2')


def test_four_weeks_checks_every_due_job_and_differences(tmp_path: Path):
    """A late settlement, an open difference and a missing run each prevent a pass."""
    config = load_config(Scene(tmp_path).config)
    start = MONDAY - timedelta(weeks=4)
    sessions = exchange_sessions(start, MONDAY)
    jobs = [
        PaperJob(
            'settle',
            s.day,
            eastern(s.day, '10:00'),
            eastern(s.day, '10:01'),
            succeeded=True,
            delayed=False,
            config_hash=config.file_hash,
        )
        for s in sessions
    ]
    fridays = [
        date(2026, 11, 13),
        date(2026, 11, 20),
        date(2026, 11, 27),
        FRIDAY,
    ]
    jobs.extend(
        PaperJob(
            'run',
            day,
            eastern(day, '16:30'),
            eastern(day, '16:31'),
            succeeded=True,
            delayed=False,
            config_hash=config.file_hash,
        )
        for day in fridays
    )
    data = paper.Evidence(sessions, [], [], '', jobs, 0, formal=config.trading_hash)
    assert 'four weeks PASS' in paper._operations(data, config, NOW)
    assert 'four weeks FAIL' in paper._operations(
        replace(data, differences=1), config, NOW
    )
    assert 'four weeks FAIL' in paper._operations(
        replace(data, failed_orders=1), config, NOW
    )
    assert 'four weeks 尚无数据' in paper._operations(
        replace(data, pending_comparisons=1), config, NOW
    )
    assert 'four weeks 尚无数据' in paper._operations(
        replace(data, jobs=jobs[:-1]), config, NOW
    )
    foreign = replace(
        jobs[1],
        config_hash='different-settings',
        started=jobs[1].started + timedelta(seconds=1),
    )
    assert 'four weeks 尚无数据' in paper._operations(
        replace(data, jobs=[*jobs, foreign]), config, NOW
    )
    jobs[1] = replace(jobs[1], finished=sessions[1].closes)
    assert 'four weeks FAIL' in paper._operations(data, config, NOW)


def test_rotations_require_a_later_batch_of_the_same_signal():
    """The reserve remains positive when a signal switches back to SPY."""
    previous = paper.Decision(date(2026, 11, 27), 'before', 0)
    current = paper.Decision(FRIDAY, 'one', 10)
    decisions = [previous, current]
    sale = Execution(MONDAY, 'one', 2, -5, 2, at_open=True, complete=True)
    buy = Execution(
        date(2026, 12, 8),
        'two',
        SPY,
        10,
        10,
        at_open=True,
        complete=True,
        follows='one',
    )
    third = replace(buy, day=date(2026, 12, 10))
    assert paper._rotations([buy, sale, third], SPY, 2, decisions) == {buy.day: True}
    assert paper._rotations([sale, third], SPY, 2, decisions) == {third.day: True}
    for invalid in (
        replace(buy, day=MONDAY),
        replace(buy, batch='one'),
        replace(buy, day=date(2026, 12, 11)),
        replace(buy, complete=False),
        replace(buy, manual=True),
        replace(buy, follows='other'),
        replace(buy, strategies=frozenset({'other'})),
        replace(buy, contract=2),
    ):
        assert not paper._rotations([sale, invalid], SPY, 2, decisions)
    assert not paper._rotations(
        [sale, buy], SPY, 2, [replace(previous, spy=8), current]
    )
    assert not paper._rotations(
        [sale, buy], SPY, 2, [replace(previous, day=date(2026, 11, 20)), current]
    )
    exit_spy = replace(sale, contract=SPY, target=0)
    reserve = replace(buy, contract=2)
    leaving = [replace(previous, spy=10), replace(current, spy=0)]
    assert paper._rotations([exit_spy, reserve], SPY, 2, leaving) == {buy.day: False}
    assert not paper._rotations(
        [replace(exit_spy, target=8), reserve], SPY, 2, decisions
    )


def test_replay_charges_each_leg_once_and_respects_closing_orders(tmp_path: Path):
    """Fill at the auctions' prices and pay the commissions IB charged."""
    first, second = activity_days(xml(STATEMENT, PURCHASE), ACCOUNT)
    values = [
        replace(
            first,
            stock=Decimal(1010),
            capital=Decimal(50000),
            commissions=Decimal('-0.35'),
        ),
        replace(second, stock=Decimal(0), capital=Decimal(50000)),
    ]
    trades = [
        Execution(FRIDAY, 'buy', SPY, 10, 10, at_open=True, complete=True),
        Execution(MONDAY, 'sell', SPY, -10, 0, at_open=False, complete=True),
    ]
    write_snapshot(
        tmp_path,
        contract_id=SPY,
        series=Series.TRADES,
        bars=[
            Bar(FRIDAY, Decimal(100), Decimal(101), Decimal(100), Decimal(101)),
            Bar(MONDAY, Decimal(102), Decimal(103), Decimal(102), Decimal(103)),
        ],
        downloaded_at=NOW,
    )
    result = replay(values, trades, tmp_path)
    assert result[0].model == Decimal('50009.65')
    assert second.commissions == -1
    assert result[1].model == Decimal('50028.65')


def test_missing_launch_day_prevents_shortening_the_measurement_period(tmp_path: Path):
    """A later statement alone cannot start the NAV curve."""
    scene = Scene(tmp_path)
    config = load_config(scene.config)
    config.paths.ledger.parent.mkdir()
    Ledger.create(config.paths.ledger).close()
    report = tmp_path / 'daily.xml'
    report.write_bytes(xml(PURCHASE))
    command = ('paper-backfill', '--since', str(FRIDAY), '--flex', str(report))
    assert 'first gap 2026-12-04' in run(scene, *command)[1]
    assert 'missing Activity statement on 2026-12-04' in run(scene, 'paper-replay')[1]
    assert run(scene, 'paper-readiness')[1].count('尚无数据') == 5
    assert (
        run(scene, 'paper-backfill', '--since', str(MONDAY), '--flex', str(report))[0]
        == 1
    )


@pytest.mark.parametrize(
    ('nav', 'deviation', 'loss'),
    [
        ('50150', 'PASS', 'PASS'),
        ('50150.001', 'FAIL', 'PASS'),
        ('40000', 'FAIL', 'PASS'),
        ('39999', 'FAIL', 'FAIL'),
    ],
)
def test_gate_limits_are_inclusive(tmp_path: Path, nav: str, deviation: str, loss: str):
    """The model buys 50 at 100, which leaves its NAV at 50,000."""
    config = load_config(Scene(tmp_path).config)
    data = observation(Decimal(nav))
    lines = paper._readiness(data, config, None, NOW)
    assert f'deviation {deviation}' in lines
    assert f'drawdown {loss}' in lines


def observation(nav: Decimal) -> paper.Evidence:
    """Twenty sessions and two distinct filled rule orders, free of charge."""
    sessions = exchange_sessions(date(2026, 11, 2), FRIDAY)[:20]
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    previous = first.opening
    values: list[DailyValue] = []
    for index, session in enumerate(sessions):
        ending = first.opening if not index else nav
        stock = Decimal(2500 if not index else 5000)
        values.append(
            replace(
                first,
                day=session.day,
                opening=previous,
                nav=ending,
                cash=ending - stock,
                stock=stock,
                capital=Decimal(50000),
            )
        )
        previous = ending
    trades = [
        Execution(sessions[0].day, 'one', SPY, 25, 25, at_open=True, complete=True),
        Execution(sessions[1].day, 'two', SPY, 25, 50, at_open=True, complete=True),
    ]
    prices = {SPY: {s.day: (Decimal(100), Decimal(100)) for s in sessions}}
    return paper.Evidence(sessions, values, trades, '', [], 0, prices=prices)


def test_idle_cash_cannot_hide_a_strategy_loss_or_price_gap(tmp_path: Path):
    """On a million-dollar account, a 4,200 loss on a 20,000 allocation is 21%."""
    config = load_config(Scene(tmp_path).config)
    config.paths.snapshots.mkdir(parents=True)
    write_snapshot(
        config.paths.snapshots,
        contract_id=SPY,
        series=Series.TRADES,
        bars=[Bar(FRIDAY, Decimal(100), Decimal(100), Decimal(79), Decimal(80))],
        downloaded_at=NOW,
    )
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    value = replace(
        first,
        opening=Decimal(1000000),
        nav=Decimal(995800),
        cash=Decimal(979800),
        stock=Decimal(16000),
        capital=Decimal(20000),
    )
    trade = Execution(FRIDAY, 'one', SPY, 200, 200, at_open=True, complete=True)
    data = paper.Evidence(
        exchange_sessions(FRIDAY, FRIDAY), [value], [trade], '', [], 0
    )
    lines = paper._readiness(data, config, None, NOW)
    assert 'strategy deviation 尚无数据' in lines
    assert 'strategy drawdown 尚无数据' in lines
    assert drawdown([value]) == Decimal('0.21')
    (comparison,) = replay([value], [trade], config.paths.snapshots)
    assert comparison.actual == 15800
    assert comparison.model == 16000
    assert comparison.allocation.idle_cash == 980000


def test_strategy_interest_and_cap_transfers_exclude_idle_wealth(tmp_path: Path):
    """A 2% opening share receives two dollars. Neither capital transfer is a gain."""
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    one = replace(
        first,
        opening=Decimal(1000000),
        nav=Decimal(1000100),
        interest=Decimal(100),
        cash=Decimal(1000100),
        capital=Decimal(20000),
    )
    two = replace(
        first,
        day=MONDAY,
        opening=one.nav,
        nav=Decimal(1100100),
        flows=Decimal(100000),
        cash=Decimal(1100100),
        capital=Decimal(30000),
    )
    three = replace(
        first,
        day=date(2026, 12, 8),
        opening=two.nav,
        nav=two.nav,
        cash=two.cash,
        capital=Decimal(10000),
    )
    curve = strategy_days([one, two, three])
    assert [row.nav for row in curve] == [20002, 30002, 10002]
    assert [row.idle_cash for row in curve] == [980098, 1070098, 1090098]
    assert drawdown([one, two, three]) == 0
    assert replay([one, two, three], [], tmp_path)[-1].cumulative == 0


def test_income_dates_refund_and_order_charges_survive_out_of_order_import(
    tmp_path: Path,
):
    """Link a later refund by original transaction across the calendar year."""
    ex = STATEMENT.replace(
        '<ChangeInDividendAccruals/>',
        '<ChangeInDividendAccruals><ChangeInDividendAccrual currency="USD" conid="2" '
        'exDate="20261204" payDate="20261207" grossAmount="10" tax="3" quantity="5" '
        'code="Po" actionID="A"/></ChangeInDividendAccruals>',
    )
    paid = (
        STATEMENT.replace('20261204', '20261207')
        .replace('dividends="0"', 'dividends="10"')
        .replace('withholdingTax="0"', 'withholdingTax="-3"')
        .replace(
            '</FlexStatement>',
            '<CashTransactions><CashTransaction type="Dividends" conid="2" amount="10" currency="USD" '
            'dateTime="20261207;000000" actionID="A" transactionID="D"/>'
            '<CashTransaction type="Withholding Tax" conid="2" amount="-3" currency="USD" '
            'dateTime="20261207" actionID="A" transactionID="T"/></CashTransactions></FlexStatement>',
        )
    )
    credit = (
        STATEMENT.replace('20261204', '20270104')
        .replace('withholdingTax="0"', 'withholdingTax="3"')
        .replace(
            '</FlexStatement>',
            '<CashTransactions><CashTransaction type="Withholding Tax" '
            'conid="2" amount="3" currency="USD" dateTime="20270104" transactionID="R" '
            'originalTransactionID="T"/></CashTransactions></FlexStatement>',
        )
    )
    ex = ex.replace('changeInDividendAccruals="0"', 'changeInDividendAccruals="7"')
    rows = activity_days(xml(credit, paid, ex), ACCOUNT)
    with closing(Ledger.create(tmp_path / 'book')) as ledger:
        ledger.backfill(ACCOUNT, FRIDAY, rows, capital=Decimal(20000))
        assert ledger.backfill(ACCOUNT, FRIDAY, rows, capital=Decimal(30000)) == 0
        recorded = list(ledger.daily_values(ACCOUNT).values())
    assert recorded[0].capital == 20000
    (posting,) = recorded[0].distributions
    assert (posting.ex_date, posting.pay_date, posting.withholding) == (
        FRIDAY,
        MONDAY,
        3,
    )
    assert recorded[1].distributions[0].action == posting.action
    (refund,) = refunds(recorded)
    assert refund.original == (MONDAY, recorded[1].distributions[1])
    assert detail_gap(recorded, []) == ''
    assert 'unmatched tax credit' in detail_gap(recorded[2:], [])


def test_v2_summary_requires_enrichment_and_a_preserved_snapshot(tmp_path: Path):
    """Old summary rows get a cap without overwriting their reported amounts."""
    from quant_trading.ledger.store import SUMMARY_SCHEMA

    path = tmp_path / 'ledger'
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SUMMARY_SCHEMA)
        db.execute('PRAGMA user_version = 2')
        db.execute('INSERT INTO paper_launch VALUES (?, ?)', (ACCOUNT, str(FRIDAY)))
        db.execute(
            'INSERT INTO paper_day VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (ACCOUNT, str(FRIDAY), '50000', '50000', '50000', *(['0'] * 8), ''),
        )
        db.commit()
    backup = tmp_path / 'v2.bak'
    with closing(Ledger.open(path)) as ledger:
        assert ledger.daily_values(ACCOUNT)[FRIDAY].capital is None
        ledger.backfill(
            ACCOUNT,
            FRIDAY,
            activity_days(xml(STATEMENT), ACCOUNT),
            capital=Decimal(20000),
            backup=backup,
        )
        assert ledger.daily_values(ACCOUNT)[FRIDAY].capital == 20000
    with closing(Ledger.open_read_only(backup)) as ledger:
        assert ledger.version() == 2


def test_commissions_match_each_leg_and_cannot_move_to_another_order(tmp_path: Path):
    """The amounts add up even when the references are switched. Reject that case."""

    def statement(day: str, contract: int, reference: str) -> str:
        return (
            STATEMENT.replace('20261204', day)
            .replace('commissions="0"', 'commissions="-1"')
            .replace(
                '</FlexStatement>',
                f'<Trades><Trade conid="{contract}" ibExecID="{reference}.01" '
                f'orderReference="{reference}" currency="USD" levelOfDetail="EXECUTION" '
                'ibCommissionCurrency="USD" ibCommission="-1"/></Trades></FlexStatement>',
            )
        )

    rows = activity_days(
        xml(statement('20261204', SPY, 'sell'), statement('20261207', 2, 'buy')),
        ACCOUNT,
    )
    trades = [
        Execution(
            FRIDAY,
            'one',
            SPY,
            -10,
            0,
            at_open=True,
            complete=True,
            order='sell',
            executions=('sell.01',),
        ),
        Execution(
            MONDAY,
            'two',
            2,
            5,
            5,
            at_open=True,
            complete=True,
            order='buy',
            executions=('buy.01',),
        ),
    ]
    with closing(Ledger.create(tmp_path / 'ledger')) as ledger:
        ledger.backfill(
            ACCOUNT,
            FRIDAY,
            [replace(row, fees=()) for row in rows],
            capital=Decimal(20000),
        )
        assert ledger.backfill(ACCOUNT, FRIDAY, rows, capital=Decimal(30000)) == 2
        assert ledger.backfill(ACCOUNT, FRIDAY, rows, capital=Decimal(30000)) == 0
        recorded = list(ledger.daily_values(ACCOUNT).values())
        assert all(row.capital == 20000 for row in recorded)
    assert detail_gap(recorded, trades) == ''
    assert 'unmatched commission' in detail_gap(
        recorded, [replace(trades[0], order='buy'), trades[1]]
    )


def test_missing_commission_detail_cannot_pass_the_first_check(tmp_path: Path):
    """The verdict must consult detail_gap even with every daily total present."""
    cfg = load_config(Scene(tmp_path).config)
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    row = replace(first, capital=cfg.capital_cap, commissions=Decimal(-1))
    data = paper.Evidence(exchange_sessions(FRIDAY, FRIDAY), [row], [], '', [], 0)
    assert 'daily records 尚无数据' in paper._readiness(data, cfg, None, NOW)


def test_a_settle_only_run_is_not_a_successful_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A tick with exit zero but no evaluation cannot be counted."""
    from quant_trading.run import cli
    from quant_trading.run.rebalance import Ending

    scene = Scene(tmp_path)
    scene.set_clock(eastern(FRIDAY, '16:12'))
    cfg = load_config(scene.config)
    cfg.paths.ledger.parent.mkdir()
    Ledger.create(cfg.paths.ledger).close()
    monkeypatch.setattr(cli, '_locked', Mock(return_value=Ending(0, 'settled only')))
    assert (
        simulated.run([str(scene.sim), 'scheduled', '--config', str(scene.config)]) == 0
    )
    with closing(scene.ledger()) as ledger:
        assert not ledger.paper_jobs(ACCOUNT)[0].succeeded


def test_discontinuous_nav_prevents_a_clean_report(tmp_path: Path):
    """A Monday opening must agree with the preceding Friday."""
    cfg = load_config(Scene(tmp_path).config)
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    friday = replace(first, capital=cfg.capital_cap)
    monday = replace(friday, day=MONDAY, opening=Decimal(49999))
    data = paper.Evidence(
        exchange_sessions(FRIDAY, MONDAY), [friday, monday], [], '', [], 0
    )
    assert 'opening NAV mismatch on 2026-12-07' in paper._readiness(
        data, cfg, None, NOW
    )


def test_an_ambiguous_tax_refund_stays_unmatched():
    """Two debits with the same action cannot be picked by their order."""
    from quant_trading.common.records import Distribution

    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    debit = Distribution(SPY, 'cash', FRIDAY, Decimal(0), Decimal(-1), action='event')
    credit = replace(debit, withholding=Decimal(1))
    (refund,) = refunds([replace(first, distributions=(debit, debit, credit))])
    assert refund.original is None


def test_reversal_never_counts_as_an_ex_date():
    """The ex date may also have a reversal."""
    text = STATEMENT.replace(
        '<ChangeInDividendAccruals/>',
        '<ChangeInDividendAccruals><ChangeInDividendAccrual conid="2" currency="USD" '
        'exDate="20261204" payDate="20261207" grossAmount="-10" tax="-3" '
        'quantity="1" code="Re"/></ChangeInDividendAccruals>',
    )
    (row,) = activity_days(xml(text), ACCOUNT)
    assert row.ex_contracts == frozenset()


def test_missing_actual_position_is_not_a_replay(tmp_path: Path):
    """A filled order needs a corresponding actual position."""
    from quant_trading.ledger.performance import MissingEvidenceError

    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    write_snapshot(
        tmp_path,
        contract_id=SPY,
        series=Series.TRADES,
        bars=[Bar(FRIDAY, *[Decimal(100)] * 4)],
        downloaded_at=NOW,
    )
    trade = Execution(FRIDAY, 'one', SPY, 1, 1, at_open=True, complete=True)
    with pytest.raises(MissingEvidenceError, match='position'):
        replay([replace(first, capital=Decimal(20000))], [trade], tmp_path)


@pytest.mark.parametrize('filled', [0, 10])
def test_missed_or_partial_exit_replays_the_target(tmp_path: Path, filled: int):
    """The model exits fully. The actual account keeps the missed shares through a fall."""
    data = observation(Decimal(50000))
    sell_day = data.sessions[2].day
    sale = Execution(sell_day, 'three', SPY, -filled, 0, at_open=True, complete=False)
    values = data.values[:2]
    previous = values[-1].nav
    for value in data.values[2:]:
        nav = Decimal(50000 - (50 - filled) * 20)
        values.append(
            replace(
                value,
                opening=previous,
                nav=nav,
                cash=Decimal(45000 + filled * 100),
                stock=Decimal((50 - filled) * 80),
            )
        )
        previous = nav
    assert data.prices is not None
    for session in data.sessions[2:]:
        data.prices[SPY][session.day] = (Decimal(100), Decimal(80))
    data = replace(data, trades=[*data.trades, sale], values=values)
    rows, issue = paper._compare(data, tmp_path)
    assert issue == ''
    assert rows[-1].model == 50000
    assert rows[-1].actual == 50000 - (50 - filled) * 20
    assert abs(rows[-1].cumulative) > Decimal('0.01')
    cfg = load_config(Scene(tmp_path).config)
    assert 'deviation FAIL' in paper._readiness(data, cfg, None, NOW)


def test_peak_deviation_survives_recovery_and_minimum_history(tmp_path: Path):
    """Only a complete 20-session period and two rule fills can yield a verdict."""
    cfg = load_config(Scene(tmp_path).config)
    data = observation(Decimal(49999))
    values = data.values.copy()
    values[4] = replace(values[4], nav=Decimal(48999), cash=Decimal(43999))
    values[5] = replace(values[5], opening=Decimal(48999))
    full = replace(data, values=values)
    result = paper._readiness(full, cfg, None, NOW)
    assert 'strategy deviation FAIL' in result
    assert f'on {values[4].day}' in result
    assert 'strategy drawdown PASS' in result
    assert 'strategy deviation 尚无数据' in paper._readiness(
        replace(data, open_rule=True), cfg, None, NOW
    )
    short = replace(full, values=values[:-1], sessions=data.sessions[:-1])
    manual = replace(
        full, trades=[data.trades[0], replace(data.trades[1], manual=True)]
    )
    for sample in (short, manual):
        lines = paper._readiness(sample, cfg, None, NOW)
        assert 'strategy deviation 尚无数据' in lines
        assert 'strategy drawdown 尚无数据' in lines


@pytest.mark.parametrize('balance', ['2500', '-2500'])
def test_opening_accrual_is_neither_a_loss_nor_a_gain(tmp_path: Path, balance: str):
    """Opening NAV includes unposted interest. Only opening cash earns an allocation."""
    text = STATEMENT.replace(
        'interestAccruals="0"', f'interestAccruals="{balance}"'
    ).replace('cash="50000"', f'cash="{50000 - Decimal(balance)}"')
    (row,) = activity_days(xml(text), ACCOUNT)
    values = [replace(row, capital=Decimal(20000))]
    assert strategy_days(values)[0].nav == 20000
    assert replay(values, [], tmp_path)[0].cumulative == 0
    assert drawdown(values) == 0


def test_wrong_historical_cap_is_refused_before_any_insert(tmp_path: Path):
    """A weekend configuration change cannot inflate the previous Friday's capital."""
    scene = Scene(tmp_path)
    report = populated(scene)
    scene.config.write_text(
        scene.config.read_text().replace('cap = "20000"', 'cap = "80000"')
    )
    status, result = run(
        scene, 'paper-backfill', '--since', str(FRIDAY), '--flex', str(report)
    )
    assert status == 1
    assert 'capital cap conflicts' in result
    with closing(scene.ledger()) as ledger:
        assert ledger.daily_values(ACCOUNT) == {}


def test_complete_sections_can_enrich_an_existing_accrual(tmp_path: Path):
    """A second download can add missing payments without duplicating the reversal."""
    from quant_trading.ledger.income import missing_detail

    text = (
        STATEMENT.replace('dividends="0"', 'dividends="10"')
        .replace('withholdingTax="0"', 'withholdingTax="-3"')
        .replace('changeInDividendAccruals="0"', 'changeInDividendAccruals="-7"')
        .replace(
            '<ChangeInDividendAccruals/>',
            '<ChangeInDividendAccruals><ChangeInDividendAccrual currency="USD" conid="2" '
            'exDate="20261130" payDate="20261204" grossAmount="-10" tax="-3" quantity="5" code="Re"/></ChangeInDividendAccruals>',
        )
    )
    payments = (
        '<CashTransactions><CashTransaction type="Dividends" conid="2" amount="10" currency="USD" dateTime="20261204"/>'
        '<CashTransaction type="Withholding Tax" conid="2" amount="-3" currency="USD" dateTime="20261204"/></CashTransactions>'
    )
    partial_row = activity_days(xml(text).replace(b'<CashTransactions/>', b''), ACCOUNT)
    full = activity_days(
        xml(text.replace('</FlexStatement>', payments + '</FlexStatement>')), ACCOUNT
    )
    with closing(Ledger.create(tmp_path / 'book')) as ledger:
        ledger.backfill(ACCOUNT, FRIDAY, partial_row, capital=Decimal(20000))
        assert missing_detail(ledger.daily_values(ACCOUNT)[FRIDAY])
        assert ledger.backfill(ACCOUNT, FRIDAY, full, capital=Decimal(20000)) == 1
        assert ledger.backfill(ACCOUNT, FRIDAY, full, capital=Decimal(20000)) == 0
        row = ledger.daily_values(ACCOUNT)[FRIDAY]
        assert len(row.distributions) == 3
        assert not missing_detail(row)
        assert detail_gap([row], []) == ''
        (monday,) = activity_days(
            xml(STATEMENT.replace('20261204', '20261207')), ACCOUNT
        )
        ledger.backfill(
            ACCOUNT,
            FRIDAY,
            [replace(monday, ex_contracts=None)],
            capital=Decimal(20000),
        )
        assert missing_detail(ledger.daily_values(ACCOUNT)[MONDAY])
        assert ledger.backfill(ACCOUNT, FRIDAY, [monday], capital=Decimal(20000)) == 1
        assert not missing_detail(ledger.daily_values(ACCOUNT)[MONDAY])


@pytest.mark.parametrize(
    ('field', 'replacement', 'reason'),
    [
        ('20270201;120000', '20261204;120000', 'later Eastern date'),
        (' whenGenerated="20270201;120000"', '', 'whenGenerated'),
        ('cash="50000"', 'cash="49999"', 'differs from NAV'),
        ('interestAccruals="0"', '', 'interestAccruals'),
        ('commissions="0"', 'commissions="1"', 'positive'),
        ('interest="0"', 'interest="0" otherFees="-1"', 'otherFees'),
        (
            '</FlexStatement>',
            '<CashTransactions><CashTransaction type="Payment In Lieu Of Dividends"/></CashTransactions></FlexStatement>',
            'payment in lieu',
        ),
        (
            '</FlexStatement>',
            '<Trades><Trade levelOfDetail="EXECUTION" currency="USD" ibCommissionCurrency="EUR"/></Trades></FlexStatement>',
            'Commission in USD',
        ),
    ],
)
def test_deployment_assumptions_have_specific_errors(
    field: str, replacement: str, reason: str
):
    """Bad timestamps, NAV components, unmodeled payments and commissions stop visibly."""
    with pytest.raises(FlexError, match=reason):
        activity_days(xml(STATEMENT.replace(field, replacement)), ACCOUNT)


def test_daily_bars_are_isolated_and_the_common_cutoff_is_visible(tmp_path: Path):
    """The next settle saves Monday, excluding Tuesday's open bar from the price history."""
    from quant_trading.data.snapshots import read_snapshot, snapshots

    scene = Scene(tmp_path)
    report = populated(scene)
    status, _ = run(
        scene, 'paper-backfill', '--since', str(FRIDAY), '--flex', str(report)
    )
    assert status == 0
    cfg = load_config(scene.config)
    before = snapshots(cfg.paths.snapshots, SPY, Series.TRADES)
    assert 'cutoff 2026-12-04 ET' in run(scene, 'paper-readiness')[1]
    today = date(2026, 12, 8)
    scene.set_closes(rising(today, top=Decimal('432.50')))
    scene.set_clock(eastern(today, '09:41'))
    assert scene.run('scheduled').status == 0
    assert snapshots(cfg.paths.snapshots, SPY, Series.TRADES) == before
    captured = snapshots(cfg.paths.snapshots / 'paper-days', SPY, Series.TRADES)
    assert read_snapshot(captured[-1].path).get_column('day').to_list()[-1] == MONDAY
    assert 'cutoff 2026-12-07 ET' in run(scene, 'paper-replay')[1]


def test_interrupted_activity_download_preserves_successful_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A forced exit in the importer cannot erase the successful job or retry decision."""
    scene = Scene(tmp_path)
    scene.config.write_text(
        scene.config.read_text() + f'activity_query_id = "{QUERY}"\n'
    )
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(FRIDAY, '16:12'))
    tick = [str(scene.sim), 'scheduled', '--config', str(scene.config)]
    assert simulated.run(tick) == 0
    run_auction(scene.sim, at=eastern(MONDAY, '09:30'), price=Decimal(431))
    scene.set_clock(eastern(MONDAY, '09:41'))
    source = Mock()
    source.activity.side_effect = KeyboardInterrupt
    monkeypatch.setattr(paper, 'activity_source', Mock(return_value=source))
    assert simulated.run(tick) == 1
    assert simulated.run(tick) == 0
    source.activity.assert_called_once()
    with closing(scene.ledger()) as ledger:
        assert [(j.job, j.succeeded) for j in ledger.paper_jobs(ACCOUNT)] == [
            ('run', True),
            ('settle', True),
        ]


def test_trading_hash_ignores_reporting_but_tracks_limits(tmp_path: Path):
    """Adding an Activity query ID cannot erase four weeks of evidence."""
    scene = Scene(tmp_path)
    original = load_config(scene.config)
    scene.config.write_text(
        scene.config.read_text() + f'activity_query_id = "{QUERY}"\n'
    )
    updated = load_config(scene.config)
    assert updated.file_hash != original.file_hash
    assert updated.trading_hash == original.trading_hash
    assert (
        replace(updated, capital_cap=Decimal(10000)).trading_hash
        != original.trading_hash
    )
    assert (
        replace(updated, limits=replace(updated.limits, max_orders=2)).trading_hash
        != original.trading_hash
    )


def test_early_close_needs_a_timely_run_and_manual_counts_are_separate(tmp_path: Path):
    """Neither morning success nor a late evaluation exercises the early-close path."""
    config = load_config(Scene(tmp_path, second_instrument=True).config)
    day = date(2026, 11, 27)
    settle = PaperJob(
        'settle',
        day,
        eastern(day, '10:00'),
        eastern(day, '10:01'),
        succeeded=True,
        delayed=False,
        config_hash=config.trading_hash,
    )
    early = replace(
        settle, job='run', started=eastern(day, '13:12'), finished=eastern(day, '13:13')
    )
    manual = Execution(
        day, 'manual', SPY, 1, 1, at_open=True, complete=True, manual=True
    )
    data = paper.Evidence(
        exchange_sessions(day, day),
        [],
        [manual],
        '',
        [settle, replace(early, succeeded=False)],
        0,
    )
    detail = paper._paths(data, config, 'QQQ')
    assert 'buy 1 (rule 0, manual 1)' in detail
    # Until Monday's cutoff the evaluation can still be done.
    assert 'early close: 0 handled, 1 not over (2026-11-27)' in detail
    timely = paper._paths(replace(data, jobs=[early]), config, 'QQQ')
    assert 'early close: 1 handled' in timely
    late = replace(early, finished=eastern(date(2026, 11, 30), '09:28'))
    over = replace(data, sessions=exchange_sessions(day, date(2026, 11, 30)))
    for jobs in ([late], [settle], [settle, replace(early, succeeded=False)]):
        detail = paper._paths(replace(over, jobs=jobs), config, 'QQQ')
        assert 'early close: 0 handled, 1 FAILED (2026-11-27)' in detail


def test_ex_date_uses_the_posting_event_date_across_sessions(tmp_path: Path):
    """An accrual reported before ex date counts only when the ex date has arrived."""
    cfg = load_config(Scene(tmp_path).config)
    text = STATEMENT.replace(
        '<ChangeInDividendAccruals/>',
        f'<ChangeInDividendAccruals><ChangeInDividendAccrual conid="{SPY}" currency="USD" '
        'exDate="20261207" payDate="20261208" grossAmount="10" tax="3" quantity="1" '
        'code="Po"/></ChangeInDividendAccruals>',
    )
    (row,) = activity_days(xml(text), ACCOUNT)
    data = paper.Evidence(
        exchange_sessions(FRIDAY, FRIDAY), [row], [], '', [], 0, own_checked=FRIDAY
    )
    assert 'SPY ex: 证据期内未发生' in paper._paths(data, cfg, None)
    later = replace(
        data, sessions=exchange_sessions(FRIDAY, MONDAY), own_checked=MONDAY
    )
    result = paper._paths(later, cfg, None)
    assert 'SPY ex: 0 handled, 1 FAILED (2026-12-07)' in result
    settled = PaperJob(
        'settle',
        MONDAY,
        eastern(MONDAY, '09:41'),
        eastern(MONDAY, '09:42'),
        succeeded=True,
        delayed=False,
        config_hash=cfg.trading_hash,
    )
    handled = paper._paths(replace(later, jobs=[settled]), cfg, None)
    assert 'SPY ex: 1 handled' in handled
    assert 'posting date differs' in result


class PathCase:
    """Evidence for check 2 that passes, for a test to spoil in one place.

    Five weeks from 2026-11-20 with Thanksgiving's and Christmas's early
    closes. The Treasury ETF pays twice. SPY pays nothing.
    """

    def __init__(self, folder: Path) -> None:
        """Lay out the statements, the jobs and two rotations of the rule."""
        self.config = load_config(Scene(folder, second_instrument=True).config)
        self.reserve = self.config.instruments[1].contract_id
        sessions = exchange_sessions(date(2026, 11, 20), date(2026, 12, 28))
        (first,) = activity_days(xml(STATEMENT), ACCOUNT)
        self.rows = [
            replace(
                first,
                day=session.day,
                capital=self.config.capital_cap,
                ex_contracts=frozenset({SPY, self.reserve}),
            )
            for session in sessions
        ]
        self.pay(self.reserve, date(2026, 12, 1))
        self.pay(self.reserve, date(2026, 12, 18))
        self.jobs = [
            PaperJob(
                job,
                day,
                start,
                start + timedelta(minutes=1),
                succeeded=True,
                delayed=False,
                config_hash=self.config.trading_hash,
            )
            for job, day, start, _ in paper._windows(
                self.config, sessions[0].day, sessions[-1].day
            )
        ]
        into, out = date(2026, 11, 27), FRIDAY
        self.decisions = [
            paper.Decision(date(2026, 11, 20), 'before', 0),
            paper.Decision(into, 'in', 10),
            paper.Decision(out, 'out', 0),
        ]
        self.trades = [
            self.trade(date(2026, 11, 30), 'in', self.reserve, -10, 1),
            self.trade(date(2026, 12, 1), 'in-2', SPY, 10, 10, follows='in'),
            self.trade(MONDAY, 'out', SPY, -10, 0),
            self.trade(date(2026, 12, 8), 'out-2', self.reserve, 10, 11, follows='out'),
        ]
        self.sessions = sessions
        self.own_ex_days: frozenset[date] = frozenset()
        self.own_checked: date | None = sessions[-1].day

    @staticmethod
    def trade(
        day: date,
        batch: str,
        contract: int,
        shares: int,
        target: int,
        follows: str | None = None,
    ) -> Execution:
        """Return one fully filled order of the rule."""
        return Execution(
            day,
            batch,
            contract,
            shares,
            target,
            at_open=True,
            complete=True,
            follows=follows,
        )

    def pay(self, contract: int, day: date) -> None:
        """Post a distribution on its ex date."""
        event = Distribution(
            contract, 'accrual', day, Decimal(1), Decimal(0), ex_date=day, code='Po'
        )
        self.rows = [
            replace(row, distributions=(*row.distributions, event))
            if row.day == day
            else row
            for row in self.rows
        ]

    def fail(self, job: str, day: date, *, delayed: bool = False) -> None:
        """Let a job fail on a day."""
        self.jobs = [
            replace(item, succeeded=False, delayed=delayed)
            if (item.job, item.day) == (job, day)
            else item
            for item in self.jobs
        ]

    def line(self) -> str:
        """Return the report's line for check 2."""
        data = paper.Evidence(
            self.sessions,
            self.rows,
            self.trades,
            '',
            self.jobs,
            0,
            decisions=self.decisions,
            own_ex_days=self.own_ex_days,
            own_checked=self.own_checked,
        )
        return paper._paths(data, self.config, 'QQQ')


THANKSGIVING_FRIDAY, CHRISTMAS_EVE = date(2026, 11, 27), date(2026, 12, 24)


def test_check_two_passes_without_what_did_not_happen(tmp_path: Path):
    """SPY paid nothing and no data came late; that is said and not held against it."""
    line = PathCase(tmp_path).line()

    assert line.startswith('2. paths PASS | buy 2 (rule 2, manual 0) | sell 2')
    assert 'rule rotation 2 (out of SPY 1, into SPY 1), manual rotation 0' in line
    assert 'Treasury ex: 2 handled' in line
    assert 'SPY ex: 证据期内未发生' in line
    assert 'early close: 2 handled' in line
    assert 'delay retry: 证据期内未发生' in line
    assert 'still needed' not in line


@pytest.mark.parametrize(
    ('spoil', 'needed'),
    [
        ('one way', 'rule rotation 1/2, rotation into SPY 0/1'),
        ('same way twice', 'rotation into SPY 0/1'),
        ('manual rotation', 'rule rotation 1/2, rotation out of SPY 0/1'),
        ('one Treasury payment', 'Treasury ex 1/2'),
        ('one sell', 'sell 1/2, rule rotation 1/2, rotation into SPY 0/1'),
    ],
)
def test_check_two_names_what_is_still_needed(tmp_path: Path, spoil: str, needed: str):
    """Each requirement alone keeps the check from passing.

    A manual buy or sell counts as one: with one rotation made by hand, only
    the rule's rotations are short.
    """
    case = PathCase(tmp_path)
    match spoil:
        case 'one way':
            case.trades[:2] = [
                replace(item, manual=True, target=99) for item in case.trades[:2]
            ]
        case 'same way twice':
            week = timedelta(days=7)
            again = [replace(t, day=t.day + 2 * week) for t in case.trades[2:]]
            case.trades = [
                *case.trades[2:],
                replace(again[0], batch='again'),
                replace(again[1], batch='again-2', follows='again'),
            ]
            case.decisions += [
                paper.Decision(FRIDAY + week, 'hold', 10),
                paper.Decision(FRIDAY + 2 * week, 'again', 0),
            ]
        case 'manual rotation':
            case.trades[2:] = [replace(item, manual=True) for item in case.trades[2:]]
        case 'one Treasury payment':
            case.rows = [
                replace(row, distributions=()) if row.day == date(2026, 12, 18) else row
                for row in case.rows
            ]
        case _:
            case.trades[0] = replace(case.trades[0], complete=False)

    line = case.line()

    assert line.startswith('2. paths FAIL')
    assert line.split('still needed: ')[1] == needed


def test_manual_buys_and_sells_count_and_manual_rotations_are_shown(tmp_path: Path):
    """The rule's own two rotations bring the buys and sells already; drills add."""
    case = PathCase(tmp_path)
    case.trades += [
        replace(case.trades[2], day=date(2026, 12, 14), batch='drill', manual=True),
        replace(
            case.trades[3],
            day=date(2026, 12, 15),
            batch='drill-2',
            follows='drill',
            manual=True,
        ),
    ]

    line = case.line()

    assert 'buy 3 (rule 2, manual 1) | sell 3 (rule 2, manual 1)' in line
    assert 'rule rotation 2 (out of SPY 1, into SPY 1), manual rotation 1' in line


@pytest.mark.parametrize('job', ['settle', 'run'])
def test_an_early_close_that_was_not_handled_fails_check_two(tmp_path: Path, job: str):
    """It happened, so both of its jobs had to succeed."""
    case = PathCase(tmp_path)
    case.fail(job, THANKSGIVING_FRIDAY)

    line = case.line()

    assert line.startswith('2. paths FAIL')
    assert f'early close: 1 handled, 1 FAILED ({THANKSGIVING_FRIDAY})' in line


def test_an_early_close_in_the_middle_of_a_week_asks_for_its_settling(tmp_path: Path):
    """No evaluation is due then, and none is missed."""
    case = PathCase(tmp_path)
    wednesday = date(2026, 12, 16)
    case.sessions = [
        replace(item, closes=item.closes - timedelta(hours=3))
        if item.day == wednesday
        else item
        for item in case.sessions
    ]
    assert 'early close: 3 handled' in case.line()

    case.fail('settle', wednesday)
    assert f'2 handled, 1 FAILED ({wednesday})' in case.line()


def test_what_can_still_be_done_leaves_check_two_open(tmp_path: Path):
    """On Christmas Eve itself the evaluation has until Monday's cutoff."""
    case = PathCase(tmp_path)
    case.fail('run', CHRISTMAS_EVE)
    case.sessions = case.sessions[:-1]
    case.rows = case.rows[:-1]

    line = case.line()

    assert line.startswith('2. paths 尚无数据')
    assert f'1 not over ({CHRISTMAS_EVE})' in line


@pytest.mark.parametrize('seen_in', ['statement', 'prices'])
@pytest.mark.parametrize('handled', [True, False])
def test_spys_ex_date_counts_once_it_comes_held_or_not(
    tmp_path: Path, seen_in: str, *, handled: bool
):
    """December 18 is an evaluation day; while SPY is not held only prices show it."""
    case = PathCase(tmp_path)
    day = date(2026, 12, 18)
    if seen_in == 'statement':
        case.pay(SPY, day)
    else:
        case.own_ex_days = frozenset({day, date(2026, 9, 18)})
    if not handled:
        case.fail('run', day)

    line = case.line()

    assert line.startswith(f'2. paths {"PASS" if handled else "FAIL"}')
    found = '1 handled' if handled else f'0 handled, 1 FAILED ({day})'
    assert f'SPY ex: {found}' in line


@pytest.mark.parametrize('retried', [True, False])
def test_late_data_must_have_been_made_up_for(tmp_path: Path, *, retried: bool):
    """A run stopped by a late bar counts as handled by a later one that succeeds."""
    case = PathCase(tmp_path)
    case.fail('run', FRIDAY, delayed=True)
    if retried:
        case.jobs.append(
            PaperJob(
                'run',
                FRIDAY,
                eastern(FRIDAY, '16:45'),
                eastern(FRIDAY, '16:46'),
                succeeded=True,
                delayed=False,
                config_hash=case.config.trading_hash,
            )
        )

    line = case.line()

    assert line.startswith(f'2. paths {"PASS" if retried else "FAIL"}')
    found = '1 handled' if retried else f'0 handled, 1 FAILED ({FRIDAY})'
    assert f'delay retry: {found}' in line


def test_an_interior_gap_is_not_a_shorter_observation_window():
    """A missing day in the middle must remain visible even with a later bar."""
    data = observation(Decimal(49999))
    assert data.prices is not None
    missing = data.sessions[3].day
    data.prices[SPY].pop(missing)
    sessions, note = paper._cutoff(
        data.sessions, {row.day: row for row in data.values}, data.prices
    )
    assert sessions == data.sessions
    assert note == ''
    assert data.gap() == f'missing TRADES bar on {missing}'


def test_a_nav_limited_batch_does_not_require_a_cap_equal_to_nav(tmp_path: Path):
    """The batch holds invested capital, which can be below the configured cap."""
    from tests.unit_tests.ledger.test_store import NOW as PREPARED
    from tests.unit_tests.ledger.test_store import new_batch

    batch = new_batch(capital=Decimal(50000))
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    with closing(Ledger.create(tmp_path / 'ledger')) as ledger:
        ledger.create_batch(batch, at=PREPARED)
        row = replace(first, day=batch.evaluation_day)
        assert ledger.backfill(ACCOUNT, row.day, [row], capital=Decimal(80000)) == 1


def test_an_incomplete_v3_history_requires_final_activity_proof(tmp_path: Path):
    """Generation and accrual data must be supplied before v3 summaries can pass."""
    from quant_trading.ledger.store import DETAIL_SCHEMA

    path = tmp_path / 'old'
    with closing(sqlite3.connect(path)) as database:
        database.executescript(DETAIL_SCHEMA)
        database.execute('PRAGMA user_version=3')
        database.execute(
            'INSERT INTO paper_launch VALUES (?,?)', (ACCOUNT, str(FRIDAY))
        )
        database.execute(
            'INSERT INTO paper_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (ACCOUNT, str(FRIDAY), '50000', '50000', '50000', *(['0'] * 8), ''),
        )
        database.execute(
            'INSERT INTO paper_cap VALUES (?,?,?)', (ACCOUNT, str(FRIDAY), '20000')
        )
        database.commit()
    with closing(Ledger.open(path)) as ledger:
        old = ledger.daily_values(ACCOUNT)[FRIDAY]
        evidence = paper.Evidence(
            exchange_sessions(FRIDAY, FRIDAY), [old], [], '', [], 0
        )
        assert 'generation time' in evidence.gap()
        ledger.backfill(
            ACCOUNT,
            FRIDAY,
            activity_days(xml(STATEMENT), ACCOUNT),
            capital=Decimal(20000),
            backup=tmp_path / 'backup',
        )
        assert ledger.version() == 6
        assert ledger.daily_values(ACCOUNT)[FRIDAY].generated is not None
