"""The paper command for the kill switch's list, against the simulated IB (design 9.1)."""

import functools
import json
from contextlib import contextmanager
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.broker.port import AccountSummary, BrokerError, BrokerOrder
from quant_trading.orders.planning import Side
from tests.paper_tests import cancels, gateway
from tests.paper_tests.common import Settings, checked_facts, write_result
from tests.simulation.broker import LIST_ORDERS, SimulatedIb, load, save
from tests.simulation.canceller import SimulatedCanceller

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from quant_trading.broker.ib import Connection

ACCOUNT = 'DU0000001'
SETTINGS = Settings('127.0.0.1', 4002, 17, ACCOUNT)
SUMMARY = AccountSummary('INDIVIDUAL', 'USD', Decimal(1000), Decimal(900), Decimal(900))
SPY = 756733
ORDERS = [
    BrokerOrder('qtest-moo-buy-1', 900001, 12, 17, SPY, Side.BUY, 1, 'MKT', 'OPG', 'PreSubmitted', 0),
    BrokerOrder('qtest-moo-buy-2', 900002, 3, 23, SPY, Side.BUY, 1, 'MKT', 'OPG', 'Inactive', 0),
    BrokerOrder('', 900003, 0, 0, SPY, Side.SELL, 1, 'LMT', 'DAY', "it's (odd)", 0),
]  # fmt: skip
UNANSWERED = (
    'stopped: IB did not answer, or the connection failed'
    ' (ConnectionResetError); nothing is reported\n'
)
COUNTED: dict[str, cancels.Fact] = {
    'listed_orders': 3,
    'orders_of_these_commands': 2,
    'orders_a_cancel_could_name': 2,
    'orders_under_this_client_id': 1,
    'statuses': 'Inactive PreSubmitted it s  odd ',
}


def canceller(path: Path, **state: Any) -> SimulatedCanceller:
    """Return a canceller over a simulated paper account with three open orders."""
    save(SimulatedIb([ACCOUNT], SUMMARY, open_orders=list(ORDERS), **state), path)
    return SimulatedCanceller(path, ACCOUNT, client_id=17)


def test_counts_the_orders_and_reports_none_of_them(tmp_path: Path):
    """The facts are counts and IB's status words, made reportable."""
    connected = canceller(tmp_path / 'ib.json')
    connected.connect()

    facts = cancels.observe(connected, 17)

    assert facts == COUNTED
    assert checked_facts(facts, allowed=cancels.FIELDS, settings=SETTINGS) == facts


def run_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated: SimulatedCanceller
) -> list[str]:
    """Run the command with the account check and the canceller replaced."""
    events: list[str] = []

    @contextmanager
    def checked(_: Settings) -> Generator[tuple[Any, str | None]]:
        events.append('account checked')
        yield None, 'INDIVIDUAL'
        events.append('check closed')

    def build(connection: Connection) -> SimulatedCanceller:
        events.append(f'canceller for client {connection.client_id}')
        return simulated

    (tmp_path / 'out').mkdir()
    monkeypatch.setattr(gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(gateway, 'paper_gateway', checked)
    monkeypatch.setattr(cancels, 'IbCanceller', build)
    monkeypatch.setattr(
        cancels,
        'write_result',
        functools.partial(write_result, directory=tmp_path / 'out'),
    )
    cancels.main(['tests.paper_tests.cancels', 'list'])
    return events


def test_the_command_checks_the_account_first_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """The account check's connection is closed before the canceller connects."""
    path = tmp_path / 'ib.json'
    simulated = canceller(path)

    events = run_command(tmp_path, monkeypatch, simulated)

    assert events == ['account checked', 'check closed', 'canceller for client 17']
    (written,) = (tmp_path / 'out').iterdir()
    report = json.loads(written.read_text(encoding='utf-8'))
    assert {name: report[name] for name in COUNTED} == COUNTED
    assert ACCOUNT not in capsys.readouterr().out
    state = load(path)
    assert state.open_orders == ORDERS
    assert state.cancels_received == []
    with pytest.raises(BrokerError, match='not connected'):
        simulated.listed_orders()


def test_a_list_that_fails_stops_the_command_with_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Nothing is reported, and the canceller is disconnected."""
    simulated = canceller(tmp_path / 'ib.json', failing={LIST_ORDERS})

    with pytest.raises(SystemExit) as stopped:
        run_command(tmp_path, monkeypatch, simulated)

    assert stopped.value.code == 1
    printed = capsys.readouterr()
    assert printed.out == ''
    assert printed.err == (
        'stopped: IB did not answer the request for listed_orders in time\n'
    )
    assert list((tmp_path / 'out').iterdir()) == []


@pytest.mark.parametrize(
    ('failure', 'line'),
    [
        (KeyboardInterrupt(), 'stopped: interrupted; nothing is reported\n'),
        (ConnectionResetError(ACCOUNT), UNANSWERED),
    ],
)
def test_a_command_that_is_interrupted_or_unanswered_stops_with_one_line(
    failure: BaseException,
    line: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """No traceback and no result, and the canceller is disconnected."""
    simulated = canceller(tmp_path / 'ib.json')

    def interrupted() -> list[Any]:
        raise failure

    monkeypatch.setattr(simulated, 'listed_orders', interrupted)

    with pytest.raises(SystemExit) as stopped:
        run_command(tmp_path, monkeypatch, simulated)

    printed = capsys.readouterr()
    assert stopped.value.code == 1
    assert (printed.out, printed.err) == ('', line)
    # Connecting again works only because the command disconnected.
    simulated.connect()
