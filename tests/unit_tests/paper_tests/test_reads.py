"""The paper command for the broker's reads, against the simulated IB (design 9.1)."""

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, override

import pytest

from quant_trading.broker.port import AccountSummary, BrokerError, BrokerOrder
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side
from tests.paper_tests import reads
from tests.paper_tests.common import PaperOnlyError, Settings, checked_facts
from tests.simulation.broker import HoursText, SimulatedBroker, SimulatedIb, save

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
SETTINGS = Settings('127.0.0.1', 4002, 17, ACCOUNT)
BAR = Bar(date(2026, 12, 11), *(Decimal(p) for p in ('510', '513.5', '509.1', '512')))
HOURS = '20261212:CLOSED;20261214:0930-20261214:1600'


def order(status: str, quantity: int, filled: int | None) -> BrokerOrder:
    """Describe an order of the simulated IB."""
    return BrokerOrder(
        'qtest-moo-buy-1', 900001, 12, 17, reads.SPY, Side.BUY, quantity, 'MKT', 'OPG',
        status, filled,
    )  # fmt: skip


def state(account_type: str = 'INDIVIDUAL') -> SimulatedIb:
    """Return a simulated paper account with one record of each kind."""
    return SimulatedIb(
        managed_accounts=[ACCOUNT],
        summary=AccountSummary(
            account_type, 'USD', Decimal(1000), Decimal(900), Decimal(900)
        ),
        positions={reads.SPY: 1},
        open_orders=[order('PreSubmitted', 1, None)],
        completed_orders=[order('Filled', 0, 1), order('Cancelled', 1, None)],
        bars={
            (reads.SPY, Series.TRADES): [BAR],
            (reads.SPY, Series.ADJUSTED_LAST): [BAR],
        },
        hours={reads.SPY: HoursText('US/Eastern', HOURS, HOURS)},
    )


def observed(path: Path, simulated: SimulatedIb) -> dict[str, reads.Fact]:
    """Run the command's reads against a simulated IB."""
    save(simulated, path)
    broker = SimulatedBroker(path, ACCOUNT)
    broker.connect()
    return reads.observe(broker, reads.SPY)


def test_counts_what_every_read_returns_and_reports_no_record(tmp_path: Path):
    """Counts what every read returns and reports no record."""
    facts = observed(tmp_path / 'ib.json', state())

    assert facts == {
        'failed_reads': '',
        'account_type': 'INDIVIDUAL',
        'currency': 'USD',
        'figures_read': True,
        'settled_cash_reported': True,
        'positions': 1,
        'open_orders': 1,
        'open_orders_without_filled_quantity': 1,
        'completed_orders': 2,
        'completed_orders_with_zero_quantity': 1,
        'completed_orders_without_filled_quantity': 1,
        'executions': 0,
        'trades_bars': 1,
        'adjusted_bars': 1,
        'last_day': '2026-12-11',
        'time_zone': 'US/Eastern',
        'liquid_spans': 1,
        'liquid_closed_days': 1,
        'trading_spans': 1,
    }
    assert checked_facts(facts, allowed=reads.FIELDS, settings=SETTINGS) == facts


def test_a_failed_read_is_named_and_the_others_still_run(tmp_path: Path):
    """A failed read is named and the others still run."""
    simulated = state()
    simulated.failing = {'positions', 'daily_bars'}
    simulated.hours[reads.SPY] = HoursText('US/Eastern', "it's (odd)", HOURS)

    facts = observed(tmp_path / 'ib.json', simulated)

    assert facts['failed_reads'] == 'positions daily_bars trading_hours'
    assert facts['first_failure'] == (
        'IB did not answer the request for positions in time'
    )
    assert 'positions' not in facts
    assert facts['open_orders'] == 1
    assert checked_facts(facts, allowed=reads.FIELDS, settings=SETTINGS) == facts


def test_a_failure_text_is_made_reportable(tmp_path: Path):
    """A failure text is made reportable."""
    simulated = state()
    simulated.hours[reads.SPY] = HoursText('US/Eastern', "it's (odd)", HOURS)

    facts = observed(tmp_path / 'ib.json', simulated)

    assert facts['failed_reads'] == 'trading_hours'
    assert checked_facts(facts, allowed=reads.FIELDS, settings=SETTINGS) == facts


def test_an_account_type_that_reads_as_live_stops_the_command(tmp_path: Path):
    """An account type that reads as live stops the command."""
    with pytest.raises(PaperOnlyError, match='live'):
        observed(tmp_path / 'ib.json', state('LIVE INDIVIDUAL'))


def test_a_failed_account_summary_ends_the_command_before_any_other_read(
    tmp_path: Path,
):
    """A failed account summary ends the command before any other read."""
    simulated = state()
    simulated.failing = {'account_summary'}
    path = tmp_path / 'ib.json'
    save(simulated, path)
    asked: list[str] = []

    class Watched(SimulatedBroker):
        """Note every read that is asked for after the summary."""

        @override
        def positions(self) -> dict[int, int]:
            """Note the read."""
            asked.append('positions')
            return super().positions()

    broker = Watched(path, ACCOUNT)
    broker.connect()

    with pytest.raises(BrokerError, match='account_summary'):
        reads.observe(broker, reads.SPY)

    assert asked == []


def test_says_when_ib_reports_no_settled_cash(tmp_path: Path):
    """Says when IB reports no settled cash."""
    simulated = state()
    simulated.summary = AccountSummary(
        'INDIVIDUAL', 'USD', Decimal(1000), Decimal(900), None
    )

    facts = observed(tmp_path / 'ib.json', simulated)

    assert facts['settled_cash_reported'] is False
    assert facts['failed_reads'] == ''


@pytest.mark.parametrize(
    ('failure', 'line'),
    [
        (KeyboardInterrupt(), 'stopped: interrupted; nothing is reported\n'),
        (
            ConnectionResetError(ACCOUNT),
            (
                'stopped: IB did not answer, or the connection failed'
                ' (ConnectionResetError); nothing is reported\n'
            ),
        ),
        (BrokerError('cannot connect to IB (TimeoutError)'), None),
    ],
)
def test_the_command_stops_with_one_line_when_interrupted_or_unanswered(
    failure: BaseException,
    line: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """No traceback and no result, and the broker is disconnected."""
    calls: list[str] = []

    class Unanswering:
        def __init__(self, _connection: object) -> None:
            calls.append('built')

        def connect(self) -> None:
            raise failure

        def disconnect(self) -> None:
            calls.append('disconnected')

    monkeypatch.setattr(reads.gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(reads, 'IbBroker', Unanswering)

    with pytest.raises(SystemExit) as stopped:
        reads.main(['tests.paper_tests.reads', 'all'])

    printed = capsys.readouterr()
    assert stopped.value.code == 1
    assert printed.out == ''
    assert printed.err == (line or 'stopped: cannot connect to IB  TimeoutError \n')
    assert calls == ['built', 'disconnected']
