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
STATEMENT = f"""<FlexStatement accountId="{ACCOUNT}" fromDate="20261204" toDate="20261204">
<AccountInformation currency="USD"/>
<EquitySummaryInBase>
<EquitySummaryByReportDateInBase reportDate="20261204" total="50000" cash="50000" stock="0"/>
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
        'levelOfDetail="EXECUTION" ibCommission="-1"/></Trades>'
    )
    path.write_bytes(
        xml(STATEMENT, PURCHASE.replace('</FlexStatement>', trade + '</FlexStatement>'))
    )
    return path


def test_end_to_end_with_a_missing_bar_then_a_complete_read_only_replay(tmp_path: Path):
    """The fill price is 431. Model open 430, close 432, size 46, model cost 3.956."""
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
    assert '20045.00   20088.04' in result
    assert 'cumulative gap -0.2143%' in result
    assert 'largest daily gaps: 2026-12-07 -0.2152%' in result
    status, result = run(scene, 'paper-readiness')
    assert status == 0
    assert 'daily records PASS' in result
    assert 'buy 1, sell 0, rotation 0' in result
    assert 'delay retry 1' in result
    assert 'four weeks 尚无数据' in result
    assert 'deviation PASS' in result
    assert 'drawdown PASS' in result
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
            MONDAY: replace(second, capital=Decimal(20000))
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
        'currency="USD" levelOfDetail="EXECUTION" ibCommission="-1"/></Trades></FlexStatement>',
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
            f'<ChangeInDividendAccruals><ChangeInDividendAccrual conid="{SPY}" exDate="20261204" quantity="10"/></ChangeInDividendAccruals>',
        )
    )
    (row,) = activity_days(xml(statement), ACCOUNT)
    row = replace(row, capital=Decimal(50000))
    assert row.ex_contracts == {SPY}
    assert replay([row], [], tmp_path)[0].model == 50002
    first = replace(row, nav=Decimal(90000), cash=Decimal(90010), flows=Decimal(50000))
    second = replace(
        row,
        day=MONDAY,
        opening=first.nav,
        nav=Decimal(40000),
        cash=Decimal(40020),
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
    data = paper.Evidence(sessions, [], [], '', jobs, 0)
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
    jobs[1] = replace(jobs[1], finished=sessions[1].closes)
    assert 'four weeks FAIL' in paper._operations(data, config, NOW)


def test_rotations_require_a_later_batch_of_the_same_signal():
    """Friday to Wednesday spans three sessions. Neither leg can be used twice."""
    sale = Execution(FRIDAY, 'one', SPY, -1, 0, at_open=True, complete=True)
    buy = Execution(MONDAY, 'two', 2, 5, 5, at_open=True, complete=True, follows='one')
    third = replace(buy, day=date(2026, 12, 9))
    assert paper._rotations([buy, sale, third], SPY, 2) == {MONDAY: False}
    assert paper._rotations([sale, third], SPY, 2) == {third.day: False}
    assert paper._rotations([sale, replace(buy, follows=None)], SPY, 2) == {
        MONDAY: True
    }
    for invalid in (
        replace(buy, day=FRIDAY),
        replace(buy, batch='one'),
        replace(buy, day=date(2026, 12, 10)),
        replace(buy, complete=False),
        replace(buy, manual=True),
        replace(buy, follows='other'),
        replace(buy, strategies=frozenset({'other'})),
        replace(buy, contract=SPY),
    ):
        assert not paper._rotations([sale, invalid], SPY, 2)


def test_replay_charges_each_leg_once_and_respects_closing_orders(tmp_path: Path):
    """Price the opening purchase and closing sale independently of actual commissions."""
    first, second = activity_days(xml(STATEMENT, PURCHASE), ACCOUNT)
    values = [
        replace(first, stock=Decimal(1010), capital=Decimal(50000)),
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
    assert result[0].model == Decimal('50009.8')
    assert result[1].model == Decimal('50029.594')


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
    assert 'first missing session 2026-12-04' in run(scene, 'paper-replay')[1]
    assert run(scene, 'paper-readiness')[1].count('尚无数据') == 5
    assert (
        run(scene, 'paper-backfill', '--since', str(MONDAY), '--flex', str(report))[0]
        == 1
    )


@pytest.mark.parametrize(
    ('nav', 'deviation', 'loss'),
    [
        ('50148.997', 'PASS', 'PASS'),
        ('50148.998', 'FAIL', 'PASS'),
        ('40000', 'FAIL', 'PASS'),
        ('39999', 'FAIL', 'FAIL'),
    ],
)
def test_gate_limits_are_inclusive(tmp_path: Path, nav: str, deviation: str, loss: str):
    """Buying 50 at 100 costs one dollar, leaving a model NAV of 49,999."""
    config = load_config(Scene(tmp_path).config)
    config.paths.snapshots.mkdir(parents=True)
    write_snapshot(
        config.paths.snapshots,
        contract_id=SPY,
        series=Series.TRADES,
        bars=[Bar(FRIDAY, Decimal(100), Decimal(100), Decimal(100), Decimal(100))],
        downloaded_at=NOW,
    )
    (first,) = activity_days(xml(STATEMENT), ACCOUNT)
    value = replace(
        first,
        nav=Decimal(nav),
        cash=Decimal(nav) - 5000,
        stock=Decimal(5000),
        capital=Decimal(50000),
    )
    trade = Execution(FRIDAY, 'one', SPY, 50, 50, at_open=True, complete=True)
    data = paper.Evidence(
        exchange_sessions(FRIDAY, FRIDAY), [value], [trade], '', [], 0
    )
    lines = paper._readiness(data, config, None, NOW)
    assert f'deviation {deviation}' in lines
    assert f'drawdown {loss}' in lines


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
    assert 'strategy deviation FAIL' in lines
    assert 'strategy drawdown FAIL | 21.0000%' in lines
    (comparison,) = replay([value], [trade], config.paths.snapshots)
    assert comparison.actual == 15800
    assert comparison.model == 15996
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
                'ibCommission="-1"/></Trades></FlexStatement>',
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
